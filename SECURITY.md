# Security Policy

## Self-Hosting Security Guidelines

MOSS manages local `tmux` sessions and AI coding agents on the host machine. When running MOSS:

- **Access Token**: Non-loopback requests require the access token stored in `~/.moss/access_token` (or configured via `MOSS_ACCESS_TOKEN`). Never share this token publicly.
- **Bind Address**: Prefer binding to `127.0.0.1` (or behind a trusted VPN / TLS reverse proxy) when exposing MOSS beyond localhost.
- **Secrets**: Never commit `.env`, `~/.moss/*.enc`, API keys, or webhook tokens.
- **Command Guard**: Consider enabling the optional cross-harness command safety guard via `python3 scripts/install_safety.py --dry-run`.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories on the repository rather than opening a public issue.
