#!/usr/bin/env python3
"""Provision a Codex owner catalog from an explicit, compatible CLI catalog.

No credentials or network access. Only include models verified for Responses
and tools; a gateway /models listing alone is not sufficient evidence.
"""
import argparse
import copy
import json
import os
from pathlib import Path


def build_catalog(source, models):
    templates = {item['slug']: item for item in source['models']}
    result = []
    for name in dict.fromkeys(models):
        if name.startswith('gpt-image'):
            raise ValueError('Image generation models are not Codex conversation models')
        if name not in templates:
            raise ValueError(f'Missing compatible catalog template for {name}')
        item = copy.deepcopy(templates[name])
        item.update(visibility='list', supported_in_api=True, prefer_websockets=False)
        if name == 'glm-5.3-flash':
            item['default_reasoning_level'] = 'low'
            item['supported_reasoning_levels'] = [
                {'effort': level, 'description': f'{level.title()} reasoning'}
                for level in ('low', 'high', 'max')
            ]
        result.append(item)
    return {'models': result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--models', nargs='+', required=True)
    args = parser.parse_args()
    catalog = build_catalog(json.loads(args.source.read_text()), args.models)
    args.home.mkdir(parents=True, exist_ok=True)
    target = args.home / 'moss-model-catalog.json'
    temporary = target.with_suffix('.json.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(catalog, stream, ensure_ascii=False, indent=2)
    temporary.chmod(0o600)
    temporary.replace(target)
    print(f'Provisioned {len(catalog["models"])} models: {target}')


if __name__ == '__main__':
    main()
