import json
from pathlib import Path
import runpy
import unittest

from gateway.callback import format_callback_materials
from gateway.client import WorkflowError
from gateway.worker import validate_outputs


NODES = Path(__file__).resolve().parents[1] / 'nodes' / 'hiagent-word-approval'
LIMIT = runpy.run_path(str(NODES / '限定CP产品并过滤一级目录-Word仅批复.txt'))
PREPARE = runpy.run_path(str(NODES / '准备当前批次-仅批复与本批清单.txt'))['handler']
MERGE_NODE = runpy.run_path(str(NODES / '合并并输出A和B-Word仅批复.txt'))
MERGE = MERGE_NODE['handler']
PHRASES = runpy.run_path(str(NODES / '话术命中转材料-代码节点.txt'))
PRODUCT = '产品甲'
BUSINESS = dict(bsnEvtId='B1', taskId='T1', userNo='U1', aspdNm=PRODUCT, prcsStage='放款')


def pdf_fact(name, value, subject='', *, negated=False):
    return dict(name=name, value=value, subject=subject, productName='', present=True,
                negated=negated, source=value, page_number=1)


def approval(*facts):
    return dict(products=[dict(productName=PRODUCT, extractedProductName=PRODUCT)], facts=list(facts))


class CpPriorityTests(unittest.TestCase):
    def test_cp_scalar_overrides_approval_and_missing_field_is_filled(self):
        resolved = LIMIT['resolve_context'](approval(
            pdf_fact('客户名称', '乙公司', '借款人'),
            pdf_fact('金额', '8000000', '乙公司'),
            pdf_fact('期限', '12个月', '乙公司'),
            pdf_fact('材料豁免', '免交营业执照', '乙公司', negated=True),
        ), dict(BUSINESS, cstNm='甲公司', ctrTamt='0'))
        customer = resolved['objects'][0]
        self.assertEqual(customer['name'], '甲公司')
        facts = {f['name']: f for f in resolved['facts'] if f['objectKey'] == customer['objectKey']}
        self.assertEqual(facts['金额']['value'], '0')
        self.assertEqual(facts['期限']['value'], '12个月')
        self.assertEqual(facts['材料豁免']['value'], '免交营业执照')

    def test_supplied_lists_exclude_pdf_only_objects_and_empty_lists_are_authoritative(self):
        extracted = approval(pdf_fact('担保人姓名', '乙公司', '乙公司'),
                             pdf_fact('上市状态', '已上市', '乙公司'),
                             pdf_fact('共同担保人姓名', '丙公司', '丙公司'),
                             pdf_fact('押品名称', '厂房', '厂房'),
                             pdf_fact('担保方式', '无担保', '借款人', negated=True))
        cp = dict(BUSINESS, subcontracts=[dict(gnrNm='甲公司', jntGnrInfs=[], SubcontractCollateralRels=[])])
        context = LIMIT['resolve_context'](extracted, cp)
        self.assertIn('甲公司', [obj['name'] for obj in context['objects'] if obj['present']])
        self.assertFalse({'乙公司', '丙公司', '厂房'} & {obj['name'] for obj in context['objects']})
        self.assertNotIn('上市状态', [fact['name'] for fact in context['facts']])
        empty = LIMIT['resolve_context'](extracted, dict(BUSINESS, subcontracts=[]))
        self.assertEqual([obj['kind'] for obj in empty['objects']], ['customer'])
        fallback = LIMIT['resolve_context'](approval(pdf_fact('押品名称', '厂房', '厂房')), BUSINESS)
        self.assertEqual([obj['name'] for obj in fallback['objects'] if obj['kind'] == 'collateral'], ['厂房'])

    def test_cp_collateral_type_controls_prefilter_despite_pdf_conflict(self):
        name = '本批材料清单.docx'
        source = '车辆甲登记为房屋'
        facts = [dict(pdf_fact('押品类型', '房屋', '车辆甲'), source=source, objectTypes=['不动产'])]
        root = dict(sourceRuleId='1', title='基本资料')
        rules = [dict(productName=PRODUCT, kind='MATERIAL', groups=[root], sourcePosition=str(index),
                      applicableObjectTypes=[kind]) for index, kind in enumerate(('不动产', '动产'))]
        business = dict(BUSINESS, subcontracts=[
            {'SubcontractCollateralRels': [{'cltlNm': '车辆甲', 'cltlTp': '车辆'}]}])
        state = dict(businessData=business, markdown=source, selected=dict(fileName=name, productName=PRODUCT))
        document = dict(fileName=name, content=source, rules=rules,
                        categories=[dict(categoryId='1', categoryName='基本资料', children=[])],
                        sections=[dict(start=0, end=len(source), categoryId='1', categoryName='基本资料')])
        output = LIMIT['handler'](dict(state=state, value=dict(products=[], facts=facts),
                                       body=document, status=200, phrases=dict(rules=[])))
        self.assertEqual(output['ok'], 'yes')
        self.assertEqual(json.loads(output['answer'])['approvalObjectTypes'], ['动产'])
        self.assertEqual([json.loads(batch) for batch in output['batches']], [[json.dumps([PRODUCT, '1'], ensure_ascii=False, separators=(',', ':'))]])

    def test_phrase_parameters_use_cp_but_keep_explicit_approval_minimum(self):
        obj = dict(objectKey='c1', name='甲公司')
        context = {'facts': [dict(objectKey='c1', name='金额', value='10000000', present=True,
                                  negated=False, origin='JSON')]}
        item = dict(amounts=[dict(subject='甲公司', purpose='合同金额', value='800万元')],
                    times=[], quote='甲公司合同金额800万元')
        self.assertEqual(PHRASES['_requirement'](obj, item, '', 1, context), '合同金额：10000000')
        self.assertEqual(PHRASES['_requirement'](obj, dict(item, quote='甲公司合同金额不低于800万元'),
                                                  '', 1, context), '合同金额：800万元')

    def test_related_person_and_asset_only_inherit_an_explicit_owner(self):
        owner = dict(objectKey='c1', kind='customer', name='甲公司', present=True)
        representative = dict(objectKey='p1', kind='subject', name='张甲', present=True)
        ambiguous_asset = dict(objectKey='t1', kind='collateral', name='车辆甲', parentKey='s1', present=True)
        contract = dict(objectKey='s1', kind='subcontract', name='从合同', parentKey='c1', present=True)
        objects = {obj['objectKey']: obj for obj in (owner, representative, ambiguous_asset, contract)}
        facts = [dict(objectKey='c1', name='法定代表人姓名', value='张甲', present=True, negated=False)]
        build_owner = MERGE_NODE['material_owner']
        self.assertEqual(build_owner({'objectKey': 'p1'}, objects, facts), '甲公司（借款人）')
        self.assertEqual(build_owner({'objectKey': 't1'}, objects, facts), '')

    def test_batch_uses_effective_facts_and_cp_objects_with_explicit_approval_decision(self):
        extracted = approval(pdf_fact('金额', '8000000', '借款人'))
        business = dict(BUSINESS, ctrTamt='10000000', subcontracts=[dict(gnrNm='甲公司')])
        context = LIMIT['resolve_context'](extracted, business)
        extracted['products'][0]['approvalDecisions'] = '本笔免交营业执照'
        state = dict(businessData=business, approval=extracted, context=context,
                     wordContext={'objects': context['objects']},
                     bundle={'rules': [dict(ruleKey='w', kind='MATERIAL', productName=PRODUCT)]})
        payload = json.loads(PREPARE(dict(state=state, value=['w']))['request'])['approval']
        self.assertIn('甲公司', [obj['name'] for obj in payload['objects']])
        self.assertEqual([f['value'] for f in payload['facts'] if f['name'] == '金额'], ['10000000'])
        self.assertEqual(payload['products'][0]['approvalDecisions'], '本笔免交营业执照')

    def test_missing_nested_list_can_be_filled_for_exact_contract_only(self):
        extracted = approval(dict(pdf_fact('押品名称', '房屋甲', '房屋甲'), parentRef='C1'),
                             dict(pdf_fact('押品名称', '房屋乙', '房屋乙'), parentRef='C2'))
        business = dict(BUSINESS, subcontracts=[
            dict(subcontractNum='C1', SubcontractCollateralRels=[]), dict(subcontractNum='C2')])
        objects = LIMIT['resolve_context'](extracted, business)['objects']
        by_key = {obj['objectKey']: obj for obj in objects}
        self.assertEqual([(obj['name'], by_key[obj['parentKey']]['name']) for obj in objects
                          if obj['kind'] == 'collateral'], [('房屋乙', 'C2')])

    def test_path_category_pinyin_order_and_owner_survive_gateway_validation(self):
        # Basic materials are spread across subdirectories whose order differs from pinyin.
        specifications = [
            ('r1', '3', '产品专项及补充材料', 'a', '资料', '安全评估', '', ''),
            ('r2', '1', '基本资料', 'x', '主体证照', '企业章程', 'c1', '甲公司'),
            ('r3', '1', '基本资料', 'y', '身份证明', '法定代表人身份证', 'c1', '甲公司'),
            ('r4', '2', '合同签约资料', 'b', '签约文件', '合同', '', ''),
        ]
        rules, decisions, paths = [], [], []
        for key, root, category, child, subcategory, title, obj, subject in specifications:
            groups = [dict(sourceRuleId=root, title=category), dict(sourceRuleId=child, title=subcategory)]
            paths.append([dict(categoryId=group['sourceRuleId'], categoryName=group['title']) for group in groups])
            rules.append(dict(ruleKey=key, productName=PRODUCT, kind='MATERIAL', groups=groups,
                              cells=['', title, '', '', '原制度']))
            decisions.append(dict(ruleKey=key, action='KEEP', applicability='APPLICABLE', reason='适用',
                                  objectKinds=['customer'] if obj else [], scopeObjectKey='', excludedObjects=[],
                                  instances=[dict(objectKey=obj, subject=subject, reason='适用', requirement='交原件')]))
        context = {'objects': [dict(objectKey='c1', kind='customer', name='甲公司',
                                    present=True, productName=PRODUCT, parentKey='')]}
        state = dict(businessData=BUSINESS, approval=dict(approval(), text='审批决议'), context=context, wordContext=context,
                     bundle=dict(rules=rules, documents=[dict(name=PRODUCT, filename='样例.docx')],
                                 categories={PRODUCT: paths}, phraseLibrary={'rules': []}))
        output = MERGE(dict(state=state, words=dict(decisions=decisions), value={}))
        self.assertEqual(output['ok'], 'yes', output['result'])
        stored, callback = validate_outputs(BUSINESS, output)
        self.assertEqual([(item['materialName'], item['materialOwner']) for item in callback['checkListItems']], [
            ('基本资料 / 身份证明 / 法定代表人身份证', '甲公司（借款人）'),
            ('基本资料 / 主体证照 / 企业章程', '甲公司（借款人）'),
            ('合同签约资料 / 签约文件 / 合同', ''),
            ('产品专项及补充材料 / 资料 / 安全评估', ''),
        ])
        self.assertTrue(all(item['policyBasis'] == '交原件' for item in callback['checkListItems']))
        sent = format_callback_materials(callback, stored)['checkListItems']
        self.assertEqual([(item['materialName'], item['materialOwner']) for item in sent],
                         [(item['materialName'], item['materialOwner']) for item in callback['checkListItems']])
        callback['checkListItems'][0]['materialOwner'] = '其他公司（借款人）'
        with self.assertRaises(WorkflowError):
            validate_outputs(BUSINESS, output)
