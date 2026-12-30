import json
from test_provider_launcher_env import _cfg, _fake_claude, _launch, EB


def test_explicit_deepseek_is_not_suffixed(tmp_path):
    cfg = _cfg(tmp_path, {'alpha': {'base_url': EB, 'context_window': '1000000',
                                  'env': {'ANTHROPIC_MODEL': 'deepseek-v4.1-flash'}}})
    result = _launch(cfg, _fake_claude(tmp_path), 'alpha', ['--model', 'deepseek-v4.1-flash'])
    assert result.returncode == 0, result.stderr
    assert '--model deepseek-v4.1-flash' in result.stdout.splitlines()[0]
    assert 'deepseek-v4.1-flash[1m]' not in result.stdout
    overlay = json.loads(result.stdout.split('\n', 1)[1])
    assert overlay['env']['ANTHROPIC_MODEL'] == 'deepseek-v4.1-flash'
