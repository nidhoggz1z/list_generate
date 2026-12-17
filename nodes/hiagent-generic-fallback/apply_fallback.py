"""Apply the four node replacements to a trusted local UAT export, preserving local bindings."""
import hashlib
import sys
from pathlib import Path

import yaml

BASE = 'd6263d7020a278e416b4ab1449b69dcb89444cb6ee7433a2831ff4fb12fc7578'
NAMES = ['按 CP 产品查找文件', 'searchFile', '准备结构化提取', '限定 CP 产品并过滤一级目录']


def build(source):
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != BASE:
        raise ValueError('基线文件与 12 月 14 日修订版不一致，请先比对现场版本。')
    wf = yaml.safe_load(raw)
    for name in NAMES:
        node, = [n for n in wf['Nodes'] if n['Name'] == name]
        code = Path(__file__).with_name(name.replace(' ', '') + '.txt').read_text(encoding='utf-8-sig')
        compile(code, name, 'exec')
        node['Configs']['Code']['Code'] = code
    wf['DisplayName'] = '材料清单生成-UAT-通用清单兜底'
    wf['Desc'] = 'CP 指定产品与流程，先精确匹配，再语义匹配，未命中时使用通用清单'
    result = yaml.safe_dump(wf, sort_keys=False, allow_unicode=True, width=1000000).encode()
    if yaml.safe_load(result) != wf:
        raise ValueError('工作流序列化后内容不一致')
    return result


if __name__ == '__main__':
    source, target = map(Path, sys.argv[1:])
    content = build(source)
    with target.open('xb') as file:
        file.write(content)
    print(target, hashlib.sha256(content).hexdigest())
