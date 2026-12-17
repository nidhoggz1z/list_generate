"""Run against a trusted HiAgent export. Arguments: workflow.yaml repository [rules]."""
from pathlib import Path
import json
import sys
import unittest

import yaml

workflow, repo = map(Path, sys.argv[1:3])
sys.path.insert(0, str(repo.resolve()))
from service.app import RuleStore

store = RuleStore(Path(sys.argv[3]) if len(sys.argv) > 3 else repo / 'rules')
nodes = yaml.safe_load(workflow.read_bytes())['Nodes']
handlers = {}
for node in nodes:
    if 'Code' in node['Configs']:
        env = {}
        exec(compile(node['Configs']['Code']['Code'], node['Name'], 'exec'), env)
        handlers[node['Name']] = env['handler']

catalog = store.files()
generic = '通用材料清单.docx'
unknown = '测试专项贷款'
exact = '法人按揭贷款'
alias = '法人房产按揭贷款'


def start(product, stage='放款'):
    biz = dict(taskId='test', userNo='u', bsnEvtId='b', replyId='r', aspdNm=product,
               replyImageUrl='https://example.invalid/test.pdf', prcsStage=stage, cstNm='测试有限公司')
    return handlers['校验 CP 并拼接影像地址'](dict(businessData=json.dumps(biz)))


def prepare(product, stage='放款', files=catalog, status=200):
    initial = start(product, stage)
    assert initial['ok'] == 'yes', initial['result']
    return handlers['按 CP 产品查找文件'](dict(state=initial['state'], body={'files': files}, status=status))


def search(p, value):
    return handlers['searchFile'](dict(state=p['state'], value=value))


def decision(product, target):
    return {'matches': [dict(extractedProductName=product, checklistProductName=target)]}


def choose(product, target='', stage='放款', files=catalog):
    p = prepare(product, stage, files)
    assert p['ok'] == 'yes', p['result']
    result = (json.dumps(decision(product, target)) if p['needs_match'] == 'yes'
              else handlers['完全匹配']({})['answer'])
    return search(p, result)


def extract(selection, markdown='审批决议：按条件执行。'):
    return handlers['准备结构化提取'](dict(state=selection['state'], value=markdown))


def limit(x, model, document, status=200):
    return handlers['限定 CP 产品并过滤一级目录'](dict(state=x['state'], value=model,
        body=document, status=status, phrases=handlers['话术库固定快照']({})['snapshot']))


class Routing(unittest.TestCase):
    def test_exact(self):
        for item in catalog:
            name = item['productName']
            if name == '通用':
                continue
            with self.subTest(name=name):
                p = prepare(name)
                self.assertEqual(p['needs_match'], 'no')
                self.assertEqual(json.loads(choose(name)['request']), {'fileName': item['fileName']})

    def test_semantic(self):
        p = prepare(alias)
        self.assertEqual(p['needs_match'], 'yes')
        self.assertEqual(json.loads(p['request'])['catalog'], [r['productName'] for r in catalog if r['productName'] != '通用'])
        x = choose(alias, exact)
        self.assertEqual(json.loads(x['request'])['fileName'], exact+'材料清单.docx')
        req = json.loads(extract(x)['request'])
        self.assertEqual((req['targetProduct'], req['checklistProduct']), (alias, exact))

    def test_fallback(self):
        self.assertEqual(prepare(unknown)['needs_match'], 'yes')
        x = choose(unknown)
        self.assertEqual(x['ok'], 'yes', x['result'])
        self.assertEqual(json.loads(x['request']), {'fileName': generic})
        state = json.loads(x['state'])
        self.assertTrue(state['selected']['fallback'])
        self.assertEqual(state['businessData']['aspdNm'], unknown)
        req = json.loads(extract(x)['request'])
        self.assertEqual((req['targetProduct'], req['checklistProduct']), (unknown, unknown))

    def test_blank(self):
        for name in [None, '', ' \t　']:
            self.assertEqual(start(name)['ok'], 'no')

    def test_invalid_directory(self):
        for rows, code in [(catalog, 503), ([], 200), (catalog + catalog[:1], 200)]:
            self.assertEqual(prepare(unknown, files=rows, status=code)['ok'], 'no')

    def test_invalid_model(self):
        p = prepare(unknown)
        for bad in [None, 'bad', {}, {'matches': []}, decision('其他产品', ''), decision(unknown, '不存在'),
                    decision(unknown, '通用'), {'matches': decision(unknown, '')['matches'] * 2}]:
            self.assertEqual(search(p, bad)['ok'], 'no', bad)

    def test_missing_generic(self):
        files = [r for r in catalog if r['productName'] != '通用']
        self.assertEqual(choose(exact, files=files)['ok'], 'yes')
        self.assertEqual(choose(alias, exact, files=files)['ok'], 'yes')
        fail = choose(unknown, files=files)
        self.assertEqual(fail['ok'], 'no')
        self.assertIn('通用材料清单', fail['result']['reason'])

    def test_word_error(self):
        for name in [exact, unknown]:
            x = extract(choose(name))
            self.assertEqual(limit(x, {}, {}, 503)['ok'], 'no')
            self.assertEqual(limit(x, {}, store.file_content('流动资金贷款材料清单.docx'))['ok'], 'no')

    def test_grc(self):
        for name in [exact, unknown]:
            state = json.loads(choose(name)['state'])
            grc = handlers['准备GRC及候选批次']
            self.assertEqual(grc(dict(state=state, status=200, body={'found': False}))['status'], 'not_found')
            self.assertEqual(grc(dict(state=state, status=503))['status'], 'unavailable')
            selected = state['selected']['productName']
            state.update(approval={}, context={}, wordContext={})
            raw = dict(productName=selected, sourcePosition='p', groups=[], ruleKey=json.dumps(['grc', selected, 'p']))
            body = dict(found=True, fileName=selected+'GRC材料清单.docx', rules=[raw])
            ready = grc(dict(state=state, status=200, body=body))
            self.assertEqual(ready['run'], 'yes')
            self.assertEqual(json.loads(ready['state'])['bundle']['rules'][0]['productName'], name)

    def test_only_generic(self):
        files = [r for r in catalog if r['productName'] == '通用']
        self.assertEqual(prepare(unknown, files=files)['needs_match'], 'no')
        self.assertTrue(json.loads(choose(unknown, files=files)['state'])['selected']['fallback'])

    def test_asset_filters(self):
        doc = store.file_content(generic)
        for value, kind, expected in [('房产', '不动产', {'2.2.1.1', '2.2.20.1'}),
                                       ('应收账款', '权利', {'2.2.12.1', '2.2.12.2'}),
                                       ('信用', '', set()), ('租金收入', '', {'2.2.12.1', '2.2.12.2'})]:
            with self.subTest(asset=value):
                name = '押品类型' if kind else ('收入类型' if value == '租金收入' else '担保方式')
                source = name + '：' + value
                x = extract(choose(unknown), source)
                fact = dict(name=name, value=value, source=source, productName=unknown,
                            objectTypes=[kind] if kind else [])
                out = limit(x, dict(facts=[fact]), doc)
                self.assertEqual(out['ok'], 'yes')
                keys = {k for batch in out['batches'] for k in json.loads(batch)}
                ids = {r['cells'][0] for r in json.loads(out['state'])['bundle']['rules'] if r['ruleKey'] in keys}
                self.assertEqual(ids & {'2.2.1.1', '2.2.20.1', '2.2.12.1', '2.2.12.2'}, expected)
                if value == '租金收入':
                    # 租金收入触发权利类候选，但不能套用经营性物业贷款的默认质押结论。
                    facts = json.loads(out['state'])['context']['facts']
                    self.assertNotIn('有效应收账款质押', [f['name'] for f in facts])

    def test_ambiguous_phrase(self):
        quote = '综合产品池额度不超过人民币1亿元，敞口额度不超过人民币1亿元，其中：测试专项贷款额度不超过人民币1亿元'
        x = extract(choose(unknown, stage='签约'), '审批决议：' + quote)
        out = limit(x, {}, store.file_content(generic))
        ctx = handlers['话书库输入优化'](dict(input=out['request']))['match_context']
        match = dict(rowKey='row:2', quote=quote, subjects=[dict(role='产品', name=unknown)], amounts=[], times=[])
        phrases = handlers['话术命中转材料'](dict(context=ctx, matches={'matches': [match]}))
        self.assertEqual(phrases['report']['matchesAccepted'], 0)
        self.assertTrue(all('不能唯一确定' in item['reason'] for item in phrases['report']['skipped']))

    def test_phrase(self):
        quote = '担保方式为：由测试担保公司提供连带责任保证担保'
        x = extract(choose(unknown, stage='签约'), '审批决议：' + quote)
        state = json.loads(x['state'])
        state['businessData']['subcontracts'] = [dict(gnrNm='测试担保公司')]
        out = limit(dict(state=state), {}, store.file_content(generic))
        ctx = handlers['话书库输入优化'](dict(input=out['request']))['match_context']
        match = dict(rowKey='row:4', quote=quote, subjects=[dict(role='企业保证人', name='测试担保公司')], amounts=[], times=[])
        phrases = handlers['话术命中转材料'](dict(context=ctx, matches={'matches': [match]}))
        self.assertEqual(phrases['report']['matchesAccepted'], 1, phrases['report'])
        merged = handlers['合并并输出 A 和 B'](dict(state=out['state'], words=[], value=phrases['phrase_result']))
        self.assertEqual(merged['ok'], 'yes', merged['result'])
        self.assertIn('保证合同', str(merged['callbackResult']['checkListItems']))
        self.assertIn('测试担保公司', str(merged['callbackResult']['checkListItems']))

    def test_signed(self):
        self.check_flow('签约', '1.1.1', '营业执照', '999万元', '自主支付')

    def test_disbursed(self):
        self.check_flow('放款', '2.1.1', '借款凭证', '1000万元', '受托支付')

    def check_flow(self, stage, row_id, title, amount, payment):
        quote = '借款人提交专项核验证明'
        text = '审批决议：' + quote + '。' + unknown + '金额' + amount + '。通用金额3000万元。其他产品金额5000万元。'
        x = extract(choose(unknown, stage=stage), text)
        amounts = [(unknown, amount), ('通用', '3000万元'), ('其他产品', '5000万元')]
        model = dict(products=[dict(productName='通用'), dict(productName='其他产品')],
                     facts=[dict(productName=n, name='指定产品总金额', value=v, source=n+'金额'+v) for n,v in amounts])
        doc = store.file_content(generic)
        self.assertEqual(len(doc['rules']), 100)
        out = limit(x, model, doc)
        self.assertEqual(out['ok'], 'yes', out['result'])
        data = json.loads(out['state'])
        self.assertEqual(data['approval']['productNameSource'], 'CP')
        self.assertEqual([f['value'] for f in data['context']['facts'] if f['name']=='有效支付方式'], [payment])
        rules = data['bundle']['rules']
        self.assertEqual(len(rules), 26 if stage == '签约' else 74)
        self.assertTrue(all(r['productName'] == unknown and stage in r['groups'][0]['title'] for r in rules))
        key = next(r['ruleKey'] for r in rules if r['cells'][0] == row_id)
        batches = []
        for batch in out['batches']:
            req = handlers['准备当前批次'](dict(state=out['state'], value=batch))
            self.assertEqual(req['ok'], 'yes')
            decisions = [dict(ruleKey=key, action='KEEP', instances=[dict(objectKey='')])] if key in json.loads(batch) else []
            checked = handlers['校验当前批次'](dict(state=out['state'], body=batch, value=decisions))
            self.assertEqual(checked['ok'], 'yes')
            batches.append(checked['answer'])
        rows = [dict(materialName='专项核验证明', subject='借款人', requirement='', evidence=quote, action='REQUIRE')]
        extra = handlers['校验批复指定材料'](dict(state=out['state'], value=rows))['materials']
        m = handlers['合并并输出 A 和 B'](dict(state=out['state'], words=batches, approval_materials=extra))
        self.assertEqual(m['ok'], 'yes', m['result'])
        callback = m['callbackResult']
        names = [i['materialName'] for i in callback['checkListItems']]
        self.assertEqual(len(names), 2, names)
        for required in [title, '专项核验证明']:
            self.assertTrue(any(required in n for n in names), names)
        for marker in ['fallback', generic, 'checklistFileName']:
            self.assertNotIn(marker, json.dumps(callback, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main(argv=[sys.argv[0]], verbosity=2)
