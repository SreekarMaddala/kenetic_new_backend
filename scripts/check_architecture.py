"""Check Lambda entry points and enforce runtime dependency boundaries."""
import ast
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def violations(root=ROOT):
    source = root / 'src'
    problems = []
    for path in (source / 'kinetic').rglob('*.py'):
        relative = path.relative_to(source)
        module = '.'.join(relative.with_suffix('').parts)
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imports = [node.module or '']
                imports += [f'{node.module}.{alias.name}' for alias in node.names]
            elif isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            else:
                continue
            for dependency in imports:
                if dependency.split('.')[0] in {'common', 'handlers'}:
                    problems.append(f'{relative}: legacy import {dependency}')
                if module.startswith('kinetic.shared.') and dependency.startswith(
                    ('kinetic.domains', 'kinetic.records', 'kinetic.application', 'kinetic.accounting')
                ):
                    problems.append(f'{relative}: shared code depends on {dependency}')
                if not path.name == 'handler.py' and dependency == 'kinetic.application':
                    problems.append(f'{relative}: application services must not import HTTP orchestration')
                if '.domains.' in dependency and dependency.endswith('.handler'):
                    problems.append(f'{relative}: domain code must not import Lambda entry points')
    template = yaml.safe_load((root / 'template.yaml').read_text(encoding='utf-8'))
    defaults = template['Globals']['Function']
    if defaults.get('CodeUri') != 'src/':
        problems.append('template.yaml: runtime CodeUri must be src/')
    seen = set()
    for name, resource in template['Resources'].items():
        if resource['Type'] != 'AWS::Serverless::Function':
            continue
        handler = resource['Properties']['Handler']
        module, entry = handler.rsplit('.', 1)
        path = source.joinpath(*module.split('.')).with_suffix('.py')
        if handler in seen:
            problems.append(f'{name}: each Lambda must have a dedicated entry point')
        seen.add(handler)
        if not path.is_file():
            problems.append(f'{name}: missing {path}')
        elif not any(isinstance(node, ast.FunctionDef) and node.name == entry
                     for node in ast.parse(path.read_text(encoding='utf-8')).body):
            problems.append(f'{name}: missing function {entry}')
    return problems


if __name__ == '__main__':
    errors = violations()
    if errors:
        raise SystemExit('\n'.join(errors))
    print('Architecture checked: dedicated Lambda entry points and one-way dependency boundaries.')
