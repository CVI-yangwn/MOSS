#!/usr/bin/env python3
"""MOSS secrets management.

Encrypts sensitive config (API tokens, proxy credentials) using a machine-derived
key. Secrets are stored in $MOSS_HOME/secrets.enc (default: ~/.moss) and
loaded at runtime.

Usage:
  python3 scripts/secrets_manager.py init     # Interactive first-time setup
  python3 scripts/secrets_manager.py show     # Print decrypted env vars
  python3 scripts/secrets_manager.py export   # Print as shell export statements
  python3 scripts/secrets_manager.py set KEY VALUE  # Set a single key
"""

import base64
import hashlib
import json
import os
import sys
import getpass

SECRETS_DIR = os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))
SECRETS_FILE = os.path.join(SECRETS_DIR, "secrets.enc")

REQUIRED_KEYS = [
    ("ANTHROPIC_BASE_URL", "Anthropic API base URL (e.g. https://api.anthropic.com)"),
    ("ANTHROPIC_AUTH_TOKEN", "Anthropic API token (sk-...)"),
    ("HTTP_PROXY", "HTTP proxy URL (leave empty to skip)"),
    ("CODEX_BASE_URL", "Codex / OpenAI API base URL (e.g. https://api.openai.com/v1)"),
    ("CODEX_API_KEY", "Codex / OpenAI API key (sk-...)"),
]


def _derive_key() -> bytes:
    seed = f"{os.getuid()}:{os.path.expanduser('~')}:moss_v1"
    return hashlib.sha256(seed.encode()).digest()


def _xor_crypt(data: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


def save_secrets(secrets: dict):
    os.makedirs(SECRETS_DIR, exist_ok=True)
    plaintext = json.dumps(secrets).encode()
    encrypted = _xor_crypt(plaintext, _derive_key())
    with open(SECRETS_FILE, "wb") as f:
        f.write(base64.b64encode(encrypted))
    os.chmod(SECRETS_FILE, 0o600)


def load_secrets() -> dict:
    if not os.path.isfile(SECRETS_FILE):
        return {}
    with open(SECRETS_FILE, "rb") as f:
        encrypted = base64.b64decode(f.read())
    plaintext = _xor_crypt(encrypted, _derive_key())
    return json.loads(plaintext.decode())


def do_init():
    print("MOSS — First-time secrets setup")
    print("=" * 40)
    existing = load_secrets()
    secrets = {}
    for key, desc in REQUIRED_KEYS:
        default = existing.get(key, "")
        hint = f" [{default[:8]}...]" if default else ""
        if "TOKEN" in key or "PROXY" in key:
            val = getpass.getpass(f"{desc}{hint}: ") or default
        else:
            val = input(f"{desc}{hint}: ") or default
        if val:
            secrets[key] = val
    save_secrets(secrets)
    print(f"\nSecrets saved to {SECRETS_FILE}")


def do_show():
    secrets = load_secrets()
    if not secrets:
        print("No secrets configured. Run: python3 scripts/secrets_manager.py init", file=sys.stderr)
        sys.exit(1)
    for k, v in secrets.items():
        print(f"{k}={v}")


def do_export():
    secrets = load_secrets()
    if not secrets:
        sys.exit(1)
    for k, v in secrets.items():
        print(f"export {k}=\"{v}\"")
    if secrets.get("HTTP_PROXY"):
        print(f"export https_proxy=\"{secrets['HTTP_PROXY']}\"")
        print(f"export http_proxy=\"{secrets['HTTP_PROXY']}\"")


def do_set(key, value):
    secrets = load_secrets()
    secrets[key] = value
    save_secrets(secrets)
    print(f"Set {key}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "init"
    if cmd == "init":
        do_init()
    elif cmd == "show":
        do_show()
    elif cmd == "export":
        do_export()
    elif cmd == "set" and len(sys.argv) >= 4:
        do_set(sys.argv[2], sys.argv[3])
    else:
        print(__doc__)
