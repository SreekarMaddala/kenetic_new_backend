"""Guard the source boundaries and deployment artifacts introduced by the refactor."""
import importlib.util
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_runtime_dependency_boundaries_and_dedicated_handlers():
    assert load_script('check_architecture').violations() == []


def test_shared_code_cannot_depend_on_domain_or_http_modules(tmp_path):
    runtime = tmp_path / 'src/kinetic/shared'
    runtime.mkdir(parents=True)
    (runtime / 'invalid.py').write_text('from kinetic.domains.finance import service\n')
    (tmp_path / 'template.yaml').write_text((ROOT / 'template.yaml').read_text(encoding='utf-8'))
    assert any('shared code depends' in error for error in load_script('check_architecture').violations(tmp_path))


def test_artifact_cleanup_refuses_paths_outside_the_build_directory(tmp_path):
    sentinel = tmp_path / '__pycache__/keep.pyc'
    sentinel.parent.mkdir()
    sentinel.write_bytes(b'keep')
    with pytest.raises(ValueError, match='inside backend/.aws-sam'):
        load_script('deploy').prune_artifacts(tmp_path)
    assert sentinel.read_bytes() == b'keep'


@pytest.mark.parametrize('domain', ['auth', 'site_control'])
def test_simple_lambda_imports_do_not_load_unrelated_business_services(domain):
    subprocess.run([
        sys.executable, '-I', '-B', '-c',
        'import importlib,sys; sys.path.insert(0,sys.argv[1]); '
        'importlib.import_module("kinetic.domains."+sys.argv[2]+".handler"); '
        'assert "kinetic.domains.payroll.service" not in sys.modules; '
        'assert "kinetic.domains.supply_chain.inventory" not in sys.modules',
        str(ROOT / 'src'), domain,
    ], check=True, capture_output=True, text=True)
