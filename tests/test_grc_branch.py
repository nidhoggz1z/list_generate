import json
from pathlib import Path
import runpy
import tempfile
import unittest
from xml.sax.saxutils import escape
from zipfile import ZipFile

from service.app import RuleStore


NODES = Path(__file__).resolve().parents[1] / 'nodes' / 'hiagent-word-approval'
PRODUCT = '产品甲'
WORD = f'{PRODUCT}材料清单.docx'
GRC = f'{PRODUCT}GRC材料清单.docx'
TASK = dict(aspdNm=PRODUCT, taskId='T1', bsnEvtId='B1', userNo='U1', prcsStage='签约')
HEADERS = ('编号', '材料名称', '提供要求', '适用条件及材料要求', '规程依据', '适用对象类型')


def dump(value):
    return json.dumps(value, ensure_ascii=False)


def node(name):
    return runpy.run_path(str(NODES / name))['handler']


def make_grc(path):
    def para(text):
        return f'<w:p><w:r><w:t>{escape(text)}</w:t></w:r></w:p>'

    def row(*values):
        cells = []
        for index, value in enumerate(values):
            span = '<w:tcPr><w:gridSpan w:val="5"/></w:tcPr>' if len(values) == 2 and index == 1 else ''
            cells.append(f'<w:tc>{span}{para(value)}</w:tc>')
        return '<w:tr>' + ''.join(cells) + '</w:tr>'

    content = para('产品编号 00000001。依据《样例规程》（上银办〔2026〕1号）。')
    content += para('表内条款引用上述制度。印发日期 2026年3月31日，拟稿部门 总行公司业务部。')
    content += '<w:tbl>' + row(*HEADERS) + row('1', '合同签约资料')
    content += row('1.1', '证明文件', '签约时', '提交原件', '第十二条', '借款人、经办行')
    content += row('1.2', '内部留档表', '签约时', '由经办行归档', '第十二条', '经办行')
    content += row('2', '放款资料')
    content += row('2.1', '放款记录', '放款时', '留档', '第十三条', '经办行')
    content += '</w:tbl>'
    with ZipFile(path, 'w') as archive:
        archive.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                         'wordprocessingml/2006/main"><w:body>' + content + '</w:body></w:document>')


def word_state():
    rule = dict(ruleKey='word-rule', productName=PRODUCT, kind='MATERIAL',
                cells=['1.1', '证明文件', '签约时', '提交复印件', 'Word 制度'],
                groups=[dict(sourceRuleId='1', title='原目录')])
    return dict(businessData=TASK, approval=dict(products=[dict(productName=PRODUCT,
                extractedProductName=PRODUCT)], facts=[], text='审批决议'), context={'objects': []},
                wordContext={'objects': []}, selected=dict(productName=PRODUCT, fileName=WORD),
                bundle=dict(rules=[rule], documents=[dict(name=PRODUCT, filename=WORD)],
                            categories={PRODUCT: [[dict(categoryId='1', categoryName='原目录')]]},
                            phraseLibrary={'rules': []}))


def keep(rule_key, requirement):
    return dict(ruleKey=rule_key, action='KEEP', applicability='APPLICABLE', objectKinds=[],
                scopeObjectKey='', reason='当前阶段适用', excludedObjects=[],
                instances=[dict(objectKey='', subject='', reason='适用', requirement=requirement)])


class GrcBranchTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name)
        self.grc = root / 'grc'
        self.grc.mkdir()
        (root / WORD).touch()
        self.store = RuleStore(root)
        make_grc(self.grc / GRC)

    def test_only_exact_match_to_an_existing_word_file(self):
        payload = self.store.grc_file_content(WORD, self.grc)
        self.assertEqual(payload['fileName'], GRC)
        self.assertEqual(payload['rules'][0]['applicableRoles'], ['借款人', '经办行'])
        self.assertIn('《样例规程》', payload['rules'][0]['policyReference']['policyBasis'])
        self.assertEqual(payload['rules'][0]['policyReference']['publishDate'], '2026年3月31日')
        other = self.grc.parent / 'other'
        other.mkdir()
        make_grc(other / '产品乙GRC材料清单.docx')
        with self.assertRaises(FileNotFoundError):
            self.store.grc_file_content(WORD, other)
        with self.assertRaises(FileNotFoundError):
            self.store.grc_file_content('产品乙材料清单.docx', other)

    def test_http_contract_reports_no_match_as_a_successful_lookup(self):
        from fastapi.testclient import TestClient
        from gateway.config import Settings
        from gateway.main import create_app

        settings = Settings(api_url='http://hiagent.example/sync', api_key='test-key',
                            storage_root=self.grc.parent / 'storage', rules_dir=self.store.root,
                            grc_rules_dir=self.grc)
        route = '/v1/grc-checklist-files/content'
        with TestClient(create_app(settings)) as client:
            match = client.post(route, json={'fileName': WORD})
            self.assertEqual(match.status_code, 200)
            self.assertTrue(match.json()['found'])
            missing = client.post(route, json={'fileName': '产品乙材料清单.docx'})
            self.assertEqual(missing.status_code, 200)
            self.assertEqual(missing.json(), {'found': False})
            self.assertEqual(client.post(route, json={'fileName': '../outside.docx'}).status_code, 422)
            (self.grc / GRC).write_bytes(b'corrupt')
            self.assertEqual(client.post(route, json={'fileName': WORD}).status_code, 503)

    def test_optional_branch_can_skip_and_valid_grc_wins_duplicates(self):
        prepare = node('准备GRC候选及批次.txt')
        merge = node('合并并输出A和B-Word仅批复.txt')
        state = word_state()
        word = dict(decisions=[keep('word-rule', '提交复印件')])
        skipped = prepare(dict(state=dump(state), status=200, body={'found': False}))
        self.assertEqual(skipped['run'], 'no')
        self.assertEqual(skipped['batches'], [])
        without_grc = merge(dict(state=state, words=word, value={}, grcState=skipped['state']))
        self.assertEqual(without_grc['callbackResult']['checkListItems'][0]['policyBasis'], '提交复印件')

        payload = self.store.grc_file_content(WORD, self.grc)
        prepared = prepare(dict(state=dump(state), status=200, body=payload))
        self.assertEqual(prepared['run'], 'yes', prepared)
        batch, = prepared['batches']
        duplicate, internal = json.loads(batch)
        request = node('准备当前批次-仅批复与本批清单.txt')(dict(state=prepared['state'], value=batch))
        self.assertEqual(json.loads(request['request'])['checklist']['rules'][1]['applicableRoles'], ['经办行'])
        decisions = dict(decisions=[keep(duplicate, '提交原件'), keep(internal, '由经办行归档')])
        checked = node('校验当前批次-Word仅批复.txt')(dict(state=prepared['state'], body=batch, value=decisions))
        merged = merge(dict(state=state, words=word, value={}, grcState=prepared['state'], grc=[checked['answer']]))
        self.assertEqual(merged['ok'], 'yes', merged['result'])
        self.assertEqual(merged['result']['data']['total'], 2)
        categories = merged['result']['data']['items'][0]['categories']
        self.assertEqual([item['categoryName'] for item in categories], ['合同签约资料'])
        self.assertEqual([(item['materialName'], item['policyBasis'], item['sourceSystem'])
                          for item in merged['callbackResult']['checkListItems']],
                         [('合同签约资料 / 内部留档表', '由经办行归档', 'GRC'),
                          ('合同签约资料 / 证明文件', '提交原件', 'GRC')])
