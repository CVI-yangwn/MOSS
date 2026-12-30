import importlib.util
import json
from pathlib import Path

import pytest

from moss import agent_secrets

spec = importlib.util.spec_from_file_location(
    'configure_codex_catalog', Path(__file__).parents[1] / 'scripts/configure_codex_catalog.py'
)
catalog_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog_module)


def test_glm_effort_matches_gateway_and_preserves_source():
    source = {'models': [{'slug': 'glm-5.3-flash', 'default_reasoning_level': 'medium'}]}
    result = catalog_module.build_catalog(source, ['glm-5.3-flash', 'glm-5.3-flash'])
    assert len(result['models']) == 1
    model = result['models'][0]
    assert model['default_reasoning_level'] == 'low'
    assert [x['effort'] for x in model['supported_reasoning_levels']] == ['low', 'high', 'max']
    assert source['models'][0]['default_reasoning_level'] == 'medium'


def test_unverified_template_and_image_models_rejected():
    with pytest.raises(ValueError):
        catalog_module.build_catalog({'models': []}, ['unknown'])
    with pytest.raises(ValueError):
        catalog_module.build_catalog({'models': []}, ['gpt-image-2'])


def test_owner_catalog_survives_repeated_render(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, '_ensure_owner_skills', lambda *a: None)
    alice = tmp_path / 'alice'
    bob = tmp_path / 'bob'
    alice.mkdir()
    bob.mkdir()
    catalog = alice / 'moss-model-catalog.json'
    catalog.write_text(json.dumps({'models': []}))
    config = {'base_url': 'http://ebill.baidu-int.com/v1', 'model': 'gpt-6.1-sol'}
    for _ in range(2):
        agent_secrets._write_codex_home(str(alice), config, str(tmp_path), 'user:alice')
    agent_secrets._write_codex_home(str(bob), config, str(tmp_path), 'user:bob')
    assert f'model_catalog_json = "{catalog}"' in (alice / 'config.toml').read_text()
    assert 'model_catalog_json' not in (bob / 'config.toml').read_text()
