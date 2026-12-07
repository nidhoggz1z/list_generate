"""Check material formatting through the HiAgent nodes used for deployment."""
import json
from pathlib import Path
import runpy
import unittest


NODES = Path(__file__).resolve().parents[1] / 'nodes' / 'hiagent-word-approval'
LIMIT = runpy.run_path(str(NODES / '限定CP产品并过滤一级目录-Word仅批复.txt'))['handler']
MERGE = runpy.run_path(str(NODES / '合并并输出A和B-Word仅批复.txt'))['handler']


class HiAgentMaterialOutputTests(unittest.TestCase):
    def render_material(self, object_types, requirement):
        product = '固定资产贷款'
        filename = '样例材料清单.docx'
        business = dict(taskId='T1', bsnEvtId='B1', userNo='U1', aspdNm=product, prcsStage='签约')
        name = '证明文件（原件）'
        source = '张甲提供保证，另以车辆和厂房作为押品'
        facts = [dict(name='担保人姓名', subject='张甲', value='张甲', source=source, productName='',
                      objectTypes=['自然人', '动产', '不动产'])]
        rule = dict(productName=product, sourcePosition='table:1/row:2', kind='MATERIAL',
                    sourceRuleId='1.1', groups=[dict(sourceRuleId='1', title='签约')],
                    cells=['1.1', name, '按条件', '签约前提交', '来源系统：放款材料\n制度依据：放款规程\n'
                           '发布日期：2026年9月29日\n发布部门：上海银行'])
        if object_types is not None:
            rule['applicableObjectTypes'] = object_types
        document = dict(fileName=filename, content='签约材料',
                        categories=[dict(categoryId='1', categoryName='签约', children=[])],
                        sections=[dict(start=0, end=4, categoryId='1', categoryName='签约')], rules=[rule])
        state = dict(businessData=business, markdown=f'审批决议：{source}。',
                     selected=dict(productName=product, fileName=filename))
        limited = LIMIT(dict(state=state, value=dict(products=[], facts=facts),
                             body=document, status=200, phrases=dict(rules=[])))
        self.assertEqual(limited['ok'], 'yes', limited['result'])
        guarantor, = json.loads(limited['state'])['wordContext']['objects']
        rule_key, = json.loads(limited['batches'][0])
        decision = dict(ruleKey=rule_key, action='KEEP', applicability='APPLICABLE', objectKinds=['guarantor'],
                        scopeObjectKey='', reason='批复明确', excludedObjects=[],
                        instances=[dict(objectKey=guarantor['objectKey'], subject='张甲',
                                        requirement=requirement, reason='签约材料')])
        merged = MERGE(dict(state=limited['state'], words=[dict(decisions=[decision])], value={}))
        self.assertEqual(merged['ok'], 'yes', merged['result'])
        group, = merged['result']['data']['items']
        category, = group['categories']
        result_item, = category['materials']
        callback_item, = merged['callbackResult']['checkListItems']
        return result_item, callback_item

    def test_applicable_object_type_controls_title_in_both_outputs(self):
        requirement = '签约前提交（含附件）'
        cases = [
            (['自然人'], '签约 / 证明文件（原件）'),
            (['动产'], '签约 / 证明文件（原件）（签约前提交（含附件））'),
            (['自然人', '不动产'], '签约 / 证明文件（原件）（签约前提交（含附件））'),
            (None, '签约 / 证明文件（原件）'),
        ]
        for object_types, expected_name in cases:
            with self.subTest(object_types=object_types):
                result, callback = self.render_material(object_types, requirement)
                self.assertEqual(result['requirement'], requirement)
                for item in (result, callback):
                    self.assertEqual(item['materialName'], expected_name)
                    self.assertEqual(item['materialOwner'], '张甲（担保人）')
                    self.assertEqual(item['policyBasis'], requirement)
                    self.assertEqual(item['sourceSystem'], '放款材料')
                    self.assertEqual(item['publishDepartment'], '上海银行')

    def test_blank_requirement_preserves_original_policy_basis(self):
        for requirement in ('', '  '):
            with self.subTest(requirement=requirement):
                result, callback = self.render_material(['动产'], requirement)
                for item in (result, callback):
                    self.assertEqual(item['materialName'], '签约 / 证明文件（原件）')
                    self.assertEqual(item['policyBasis'], '放款规程')


if __name__ == '__main__':
    unittest.main()
