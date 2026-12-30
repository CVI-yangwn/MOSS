"""Small dependency-free HTTP sidecar used for rendered local file shares."""

from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import re
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")
TEXT_EXTENSIONS = {".txt", ".csv", ".json", ".yaml", ".yml", ".xml", ".log", ".py", ".js", ".ts", ".css", ".sh", ".bash", ".toml", ".ini", ".cfg", ".conf", ".go", ".rs", ".java", ".c", ".cpp", ".h"}
MARKDOWN_EXTENSIONS = {".md", ".markdown"}
REPO_ROOT = Path(__file__).resolve().parents[1]


def _registry(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"shares": {}}


def _record(path: str, token: str) -> dict | None:
    if not TOKEN_RE.match(token):
        return None
    item = _registry(path).get("shares", {}).get(token)
    if not isinstance(item, dict):
        return None
    if float(item.get("expiresAt", 0)) <= time.time():
        return None
    target = os.path.realpath(str(item.get("path", "")))
    if not os.path.isfile(target):
        return None
    return {**item, "path": target}


def _markdown_page(item: dict, route: str) -> bytes:
    title = html.escape(str(item.get("name") or "file"))
    raw_url = route + "?raw=1"
    download_url = route + "?download=1"
    source = json.dumps(raw_url)
    return f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{title}</title><script src='/__moss_assets/marked.min.js'></script><style>body{{max-width:960px;margin:32px auto;padding:0 20px;font:15px/1.6 system-ui,sans-serif;color:#1f2937}}pre{{background:#f3f4f6;padding:14px;overflow:auto}}code{{font-family:ui-monospace,monospace}}img{{max-width:100%}}.bar{{display:flex;gap:12px;justify-content:flex-end;margin-bottom:16px}}a{{color:#2563eb}}</style></head><body><div class='bar'><a href='{html.escape(download_url)}'>Download</a></div><main id='content'>Loading...</main><script>fetch({source}).then(r=>r.text()).then(t=>{{document.getElementById('content').innerHTML=marked.parse(t)}}).catch(e=>{{document.getElementById('content').textContent=e}})</script></body></html>""".encode()


def _text_page(item: dict, route: str, language: str) -> bytes:
    title = html.escape(str(item.get("name") or "file"))
    raw_url = route + "?raw=1"
    download_url = route + "?download=1"
    source = json.dumps(raw_url)
    language = html.escape(language)
    return f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{title}</title><script src='/__moss_assets/highlight.min.js'></script><style>body{{margin:0;background:#111827;color:#e5e7eb;font:14px/1.55 ui-monospace,monospace}}.bar{{position:sticky;top:0;display:flex;justify-content:space-between;align-items:center;padding:10px 16px;background:#1f2937;font-family:system-ui,sans-serif}}a{{color:#93c5fd}}pre{{margin:0;padding:18px;overflow:auto;white-space:pre}}code{{font-family:inherit}}</style></head><body><div class='bar'><span>{title}</span><a href='{html.escape(download_url)}'>Download</a></div><pre><code id='content' class='language-{language}'>Loading...</code></pre><script>fetch({source}).then(r=>r.text()).then(t=>{{const e=document.getElementById('content');e.textContent=t;hljs.highlightElement(e)}}).catch(e=>{{document.getElementById('content').textContent=e}})</script></body></html>""".encode()


class FileShareHandler(BaseHTTPRequestHandler):
    server_version = "MossFileShare/1.0"

    @property
    def registry_path(self) -> str:
        return str(self.server.registry_path)  # type: ignore[attr-defined]

    def _send_bytes(self, data: bytes, media_type: str, status: int = 200, disposition: str = ""):
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(data)))
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._handle(False)

    def do_HEAD(self):  # noqa: N802
        self._handle(True)

    def _handle(self, head: bool):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/__moss_health":
            self._send_bytes(b"ok\n", "text/plain; charset=utf-8")
            return
        asset_names = {
            "/__moss_assets/marked.min.js": "marked.min.js",
            "/__moss_assets/highlight.min.js": "highlight.min.js",
        }
        if parsed.path in asset_names:
            asset = REPO_ROOT / "moss" / "static" / "vendor" / asset_names[parsed.path]
            if asset.is_file():
                self._send_file(str(asset), "application/javascript; charset=utf-8", head=head)
            else:
                self.send_error(404)
            return
        parts = parsed.path.split("/")
        if len(parts) < 4 or parts[1] != "f":
            self.send_error(404)
            return
        token = parts[2]
        item = _record(self.registry_path, token)
        if not item:
            self.send_error(404, "Share expired or not found")
            return
        target = item["path"]
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        download = query.get("download", [""])[0] == "1"
        raw = query.get("raw", [""])[0] == "1"
        ext = Path(target).suffix.lower()
        route = parsed.path
        if ext in MARKDOWN_EXTENSIONS and not raw and not download:
            self._send_bytes(_markdown_page(item, route), "text/html; charset=utf-8", status=200)
            return
        if ext in TEXT_EXTENSIONS and not raw and not download:
            self._send_bytes(_text_page(item, route, ext.lstrip(".")), "text/html; charset=utf-8", status=200)
            return
        if raw or ext in TEXT_EXTENSIONS:
            try:
                data = Path(target).read_bytes()
            except OSError:
                self.send_error(404)
                return
            disposition = f"attachment; filename*=UTF-8''{urllib.parse.quote(item.get('name', Path(target).name))}" if download else ""
            self._send_bytes(data, "text/plain; charset=utf-8", disposition=disposition)
            return
        media_type = mimetypes.guess_type(target)[0] or "application/octet-stream"
        disposition = f"attachment; filename*=UTF-8''{urllib.parse.quote(item.get('name', Path(target).name))}" if download else ""
        self._send_file(target, media_type, head=head, disposition=disposition)

    def _send_file(self, path: str, media_type: str, *, head: bool = False, disposition: str = ""):
        try:
            size = os.path.getsize(path)
            start, end = 0, size - 1
            range_header = self.headers.get("Range")
            if range_header and range_header.startswith("bytes="):
                start_text, end_text = range_header[6:].split(",", 1)[0].split("-", 1)
                if start_text:
                    start = int(start_text)
                    end = int(end_text) if end_text else size - 1
                else:
                    suffix = int(end_text)
                    start = max(0, size - suffix)
                if start > end or start >= size:
                    self.send_error(416)
                    return
                end = min(end, size - 1)
            length = end - start + 1
            self.send_response(206 if (start or end != size - 1) else 200)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if start or end != size - 1:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if disposition:
                self.send_header("Content-Disposition", disposition)
            self.end_headers()
            if not head:
                with open(path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining:
                        chunk = f.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
        except OSError:
            self.send_error(404)

    def log_message(self, _format, *_args):
        return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", required=True)
    parser.add_argument("--host", default=os.environ.get("MOSS_FILE_SHARE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), FileShareHandler)
    server.registry_path = args.registry  # type: ignore[attr-defined]
    server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
