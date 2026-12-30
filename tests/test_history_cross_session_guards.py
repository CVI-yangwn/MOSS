from pathlib import Path


def test_markdown_cache_key_preserves_middle_image_identity():
    html = Path('moss/static/index.html').read_text()
    body = html.split('function markdownCacheKey(text, cwd)',1)[1].split('\n    }',1)[0]
    # a0853e6 scoped the key by session so same-cwd sessions don't share renders.
    assert "scope = sessionHistoryKey(selectedSession.value)" in body
    assert "JSON.stringify([scope, cwd || '', value])" in body
    assert 'slice(' not in body
    assert 'requestEpoch !== selectionEpoch || requestHistorySeq !== historyLoadSeq' in html
