"""Build and deploy the prepared template, rejecting per-method permissions."""
import argparse
import ast
import os
from pathlib import Path
import shutil
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]


def validate_build(path):
    template = yaml.safe_load(path.read_text(encoding='utf-8'))
    resources = template['Resources']
    for name, resource in resources.items():
        if resource['Type'] == 'AWS::Serverless::Function':
            properties = resource.get('Properties', {})
            if any(event.get('Type') == 'HttpApi' for event in properties.get('Events', {}).values()):
                raise ValueError(f'{name} still generates per-method permissions; refusing deployment')
            code = (path.parent / properties['CodeUri']).resolve()
            if not code.is_relative_to(path.parent.resolve()):
                raise ValueError(f'{name} artifact is outside the build directory')
            module, entry = properties['Handler'].rsplit('.', 1)
            source = code.joinpath(*module.split('.')).with_suffix('.py')
            if not source.is_file():
                raise ValueError(f'{name} is missing its Lambda handler')
            definitions = ast.parse(source.read_text(encoding='utf-8'))
            if not any(isinstance(node, ast.FunctionDef) and node.name == entry for node in definitions.body):
                raise ValueError(f'{name} is missing its Lambda entry point')
            forbidden = {'.git', 'tests', 'scripts', 'docs', '.pytest_cache', '__pycache__'}
            if any(part in forbidden for item in code.rglob('*') for part in item.relative_to(code).parts):
                raise ValueError(f'{name} contains non-runtime artifacts')
            # A fresh isolated process prevents source-tree imports from hiding
            # missing files in a built Lambda package.
            subprocess.run([
                sys.executable, '-I', '-B', '-c',
                'import importlib,sys; sys.path.insert(0,sys.argv[1]); '
                'assert callable(getattr(importlib.import_module(sys.argv[2]),sys.argv[3]))',
                str(code), module, entry,
            ], check=True, capture_output=True, text=True)
    permissions = sum(resource['Type'] == 'AWS::Lambda::Permission' for resource in resources.values())
    paths = resources['KineticHttpApi']['Properties']['DefinitionBody']['paths']
    if permissions != len(paths):
        raise ValueError('Expected one invocation permission per API path')
    print(f'Checked deployment: {permissions} path permissions; no per-method permissions.', flush=True)


def prune_artifacts(build_dir):
    build_dir = build_dir.resolve()
    expected = (ROOT / '.aws-sam').resolve()
    if not build_dir.is_relative_to(expected):
        raise ValueError('Artifact cleanup must remain inside backend/.aws-sam')
    pruned = 0
    for func_dir in build_dir.iterdir():
        if func_dir.is_dir() and (func_dir / 'kinetic').exists():
            for cache in func_dir.rglob('__pycache__'):
                if not cache.resolve().is_relative_to(build_dir):
                    raise ValueError('Cache path escapes the build directory')
                shutil.rmtree(cache)
                pruned += 1
    if pruned:
        print(f'Pruned {pruned} non-runtime files/folders from Lambda packages.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-only', action='store_true')
    parser.add_argument('--config-env', default='dev')
    parser.add_argument('--frontend-root', type=Path, help='Path to the ERP frontend checkout')
    args = parser.parse_args()
    sam = shutil.which('sam')
    if not sam:
        raise SystemExit('AWS SAM CLI is required')
    subprocess.run([sys.executable, str(ROOT / 'scripts/check_architecture.py')], cwd=ROOT, check=True)
    contract_check = [sys.executable, str(ROOT / 'scripts/export_contracts.py'), '--check']
    if args.frontend_root:
        contract_check.extend(['--frontend-root', str(args.frontend_root.resolve())])
    subprocess.run(contract_check, cwd=ROOT, check=True)
    subprocess.run([sys.executable, '-X', 'utf8', str(ROOT / 'scripts/prepare_deploy.py')], cwd=ROOT, check=True)
    sam_env = {**os.environ, 'PYTHONUTF8': '1'}
    subprocess.run([sam, 'build', '--template-file', str(ROOT / '.aws-sam/prepared-template.yaml')],
                   cwd=ROOT, env=sam_env, check=True)
    build_dir = ROOT / '.aws-sam/build'
    prune_artifacts(build_dir)
    built = build_dir / 'template.yaml'
    validate_build(built)
    if not args.build_only:
        subprocess.run([sam, 'deploy', '--config-env', args.config_env,
                        '--config-file', str(ROOT / 'samconfig.toml'),
                        '--template-file', str(built)], cwd=ROOT, env=sam_env, check=True)


if __name__ == '__main__':
    main()
