from moss import paths


def test_managed_cli_wins_over_ambient_account_wrapper(tmp_path, monkeypatch):
    monkeypatch.delenv('MOSS_CLAUDE_BIN', raising=False)
    monkeypatch.delenv('CLAUDE_BIN', raising=False)
    monkeypatch.setenv('MOSS_TOOL_HOME', str(tmp_path))
    cli = tmp_path / 'npm-global/bin/claude'
    cli.parent.mkdir(parents=True)
    cli.write_text('#!/bin/sh\nexit 0\n')
    cli.chmod(0o700)
    monkeypatch.setattr(paths.shutil, 'which', lambda name: '/corporate/multi-account/claude')
    assert paths.find_claude_bin() == str(cli)


def test_explicit_binary_override_wins(tmp_path, monkeypatch):
    cli = tmp_path / 'official-claude'
    cli.write_text('#!/bin/sh\nexit 0\n')
    cli.chmod(0o700)
    monkeypatch.setenv('MOSS_CLAUDE_BIN', str(cli))
    assert paths.find_claude_bin() == str(cli)
