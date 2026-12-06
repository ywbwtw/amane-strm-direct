"""STRM 中转: 把上游字节原样转出, 顺带把 Content-Type 改成视频类型.

为什么需要: Amane 的播放代理只放行 ``video/*`` 与 ``audio/*``, 而 115 等 CDN 对
``.mp4`` 直链一律回 ``application/octet-stream``, 于是代理直接 502.
这一层不改内容, 不缓存, 只改类型; ``Range`` / ``Content-Range`` / 状态码全部原样透传,
因此拖动进度条仍然可用.

只用标准库, 单文件: ``python relay.py --port 8025``.

接口:
    GET /                      说明页 (给人看)
    GET /p?u=<urlsafe-base64 的上游地址>&ct=<可选 Content-Type>&h=<可选请求头>&k=<可选 token>
    GET /health
"""

from __future__ import annotations

import argparse
import base64
import binascii
import http.client
import json
import os
import sys
import threading
import time
from collections import Counter, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urljoin, urlsplit

CHUNK = 64 * 1024
MAX_REDIRECTS = 5
TIMEOUT = 30.0

#: 原样透传的响应头. ``content-type`` 不在其中: 这是我们存在的理由.
PASSTHROUGH = (
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
)

GUESS = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ts": "video/mp2t",
    ".flv": "video/x-flv",
}

REDIRECTS = (301, 302, 303, 307, 308)

#: 不允许调用方覆盖的请求头: 会破坏这一跳的语义.
HOP = frozenset({"connection", "keep-alive", "transfer-encoding", "content-length", "accept-encoding", "host"})

#: 诊断用的请求记录: ``/stats`` 直接读这里. 只在内存, 重启即清空.
_STARTED = time.time()
_STATS_LOCK = threading.Lock()
_RECENT: deque[dict[str, object]] = deque(maxlen=40)
_COUNTS: Counter[str] = Counter()
_TOTAL = 0

INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>strm-relay</title>
<style>
  :root { color-scheme: light }
  body { margin:0; padding:40px 24px; background:#f5f6f8; color:#1c1f23;
         font:15px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif }
  main { max-width:660px; margin:0 auto; background:#fff; border:1px solid #e3e5e9;
         border-radius:12px; padding:28px 32px }
  h1 { margin:0 0 4px; font-size:20px }
  p.sub { margin:0 0 22px; color:#6b7280; font-size:14px }
  .ok { display:inline-block; padding:2px 10px; border-radius:999px; font-size:13px;
        background:#e7f7ed; color:#0f7b3f; border:1px solid #b8e6c9 }
  h2 { font-size:14px; margin:24px 0 8px; color:#374151 }
  code { background:#f0f1f3; padding:1px 5px; border-radius:4px; font-size:13px;
         font-family:ui-monospace,Consolas,monospace }
  pre { background:#f7f8fa; border:1px solid #e6e8ec; border-radius:8px;
        padding:12px 14px; overflow-x:auto; font-size:13px; margin:8px 0 }
  ul { margin:8px 0; padding-left:20px } li { margin:4px 0 }
  .note { margin-top:22px; padding:12px 14px; background:#fffbeb; border:1px solid #fde68a;
          border-radius:8px; font-size:13.5px; color:#7c5e10 }
</style></head><body><main>
<h1>strm-relay <span class="ok">运行中</span></h1>
<p class="sub">把上游的 <code>application/octet-stream</code> 改写成视频类型，供 Amane 播放代理取流。</p>

<h2>它不是网页，直接打开根路径没有意义</h2>
<p>这条服务只提供两个入口：</p>
<ul>
  <li><code>/health</code> —— 自检，返回 <code>ok</code></li>
  <li><code>/p?u=...&amp;ct=...&amp;h=...&amp;k=...</code> —— 由 strm.direct 插件自动拼接，无需手填</li>
</ul>
<p>所以在 Amane 插件的「中转服务地址」里只填本服务的根地址，<b>不要带 <code>/p</code></b>：</p>
<pre>http://本机地址:8025</pre>

<h2>当前状态</h2>
<ul>
  <li>token 校验：{{TOKEN}}</li>
  <li>Range / Content-Range / 状态码：原样透传（拖动可用）</li>
  <li>内容：不改一个字节，不缓存，不转码</li>
</ul>

<div class="note">若播放仍报「播放来源不是可播放的媒体」，说明请求没有走到这里：检查插件里的地址是否填错、Amane 容器能否访问本服务的 IP 与端口。</div>
</main></body></html>
"""


def _unb64(raw: str) -> bytes | None:
    padded = raw + "=" * (-len(raw) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError):
        return None


def decode_headers(raw: str) -> dict[str, str]:
    """``h`` 参数: base64url 的 JSON 对象, 由插件把 Referer / Cookie 之类带进来."""
    if not raw:
        return {}
    blob = _unb64(raw)
    if blob is None:
        return {}
    try:
        data = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in data.items():
        name, text = str(key).strip(), str(value).strip()
        if not name or not text or any(ch in name for ch in "\r\n:") or any(ch in text for ch in "\r\n"):
            continue
        if name.casefold() in HOP:
            continue
        out[name] = text
    return out


def guess_type(url: str) -> str:
    path = url.split("#", 1)[0].split("?", 1)[0]
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return "video/mp4"
    return GUESS.get("." + name.rsplit(".", 1)[-1].casefold(), "video/mp4")


def decode_target(raw: str) -> str:
    padded = raw + "=" * (-len(raw) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return ""


def encode_target(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def _connect(url: str) -> tuple[http.client.HTTPConnection, str]:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("只支持 http/https 地址")
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    port = parts.port
    if parts.scheme == "https":
        return http.client.HTTPSConnection(parts.hostname, port, timeout=TIMEOUT), target
    return http.client.HTTPConnection(parts.hostname, port, timeout=TIMEOUT), target


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "strm-relay"
    sys_version = ""

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stdout.write("[relay] %s %s\n" % (self.address_string(), fmt % args))
        sys.stdout.flush()

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve(head=True)

    def do_GET(self) -> None:  # noqa: N802
        self._serve(head=False)

    # -- 入口 ---------------------------------------------------------------

    def _serve(self, *, head: bool) -> None:
        parts = urlsplit(self.path)
        if parts.path == "/health":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return

        if parts.path in {"/", "/index.html"}:
            self._index(head=head)
            return

        if parts.path == "/stats":
            self._stats(head=head)
            return

        entry = self._new_entry(parts, head=head)
        query = parse_qs(parts.query)
        token = getattr(self.server, "token", "")
        if token and query.get("k", [""])[0] != token:
            self._fail(403, "token 不对", entry=entry)
            return

        url = decode_target(query.get("u", [""])[0])
        if not url:
            self._fail(400, "缺少或无法解析 u 参数", entry=entry)
            return
        entry["u"] = url

        declared = query.get("ct", [""])[0].strip() or guess_type(url)
        self._proxy(url, declared, extra=decode_headers(query.get("h", [""])[0]), head=head, entry=entry)

    # -- 诊断 ---------------------------------------------------------------

    def _new_entry(self, parts, *, head: bool) -> dict[str, object]:
        global _TOTAL
        entry: dict[str, object] = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "client": self.client_address[0],
            "method": "HEAD" if head else "GET",
            "path": parts.path,
            "range": self.headers.get("Range", ""),
            "u": "",
            "upstream": None,
            "reply": None,
            "error": None,
        }
        with _STATS_LOCK:
            _TOTAL += 1
            _RECENT.append(entry)
        return entry

    def _stats(self, *, head: bool) -> None:
        with _STATS_LOCK:
            payload = {
                "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_STARTED)),
                "uptime_s": int(time.time() - _STARTED),
                "total": _TOTAL,
                "by_reply": dict(_COUNTS),
                "token": bool(getattr(self.server, "token", "")),
                "recent": list(_RECENT),
            }
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _index(self, *, head: bool) -> None:
        """根路径给人看: 这条服务没有网页界面, 直接访问会显得像坏了."""
        token_state = "已启用 (插件里要填同一个 token)" if getattr(self.server, "token", "") else "未启用"
        body = INDEX_HTML.replace("{{TOKEN}}", token_state).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _fail(self, status: int, detail: str, *, entry: dict[str, object] | None = None) -> None:
        if entry is not None:
            entry["reply"] = status
            entry["error"] = detail
            with _STATS_LOCK:
                _COUNTS[str(status)] += 1
        body = f"{status} {detail}\n".encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- 转发 ---------------------------------------------------------------

    def _open(
        self, url: str, head: bool, extra: dict[str, str]
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, str]:
        """发出上游请求, 自己跟跳转 (跨主机的 302 由这里吃掉)."""
        range_header = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        agent = self.headers.get("User-Agent") or "strm-relay/1.0"
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            conn, target = _connect(current)
            headers = {"Accept-Encoding": "identity", "Connection": "close", "User-Agent": agent}
            headers.update(extra)
            headers["Accept-Encoding"] = "identity"
            headers["Connection"] = "close"
            if range_header:
                headers["Range"] = range_header
            if if_range:
                headers["If-Range"] = if_range
            conn.request("HEAD" if head else "GET", target, headers=headers)
            response = conn.getresponse()
            if response.status in REDIRECTS:
                location = response.getheader("Location")
                conn.close()
                if not location:
                    raise ValueError("上游跳转缺少 Location")
                current = urljoin(current, location)
                continue
            return conn, response, current
        raise ValueError("上游跳转过多")

    def _proxy(
        self, url: str, content_type: str, *, extra: dict[str, str], head: bool, entry: dict[str, object] | None = None
    ) -> None:
        try:
            conn, response, _final = self._open(url, head, extra)
        except Exception as exc:  # noqa: BLE001 - 任何上游问题都按 502 报告
            self._fail(502, f"上游取流失败: {exc}", entry=entry)
            return

        if entry is not None:
            entry["upstream"] = response.status
            entry["reply"] = response.status
            with _STATS_LOCK:
                _COUNTS[str(response.status)] += 1

        try:
            length = response.getheader("content-length")
            chunked = length is None and not head

            self.send_response_only(response.status)
            self.send_header("Content-Type", content_type)
            for name in PASSTHROUGH:
                if name == "content-length":
                    continue
                value = response.getheader(name)
                if value:
                    self.send_header(name, value)
            if length is not None:
                self.send_header("Content-Length", length)
            elif chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

            if head:
                return

            try:
                while True:
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    if chunked:
                        self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    else:
                        self.wfile.write(chunk)
                if chunked:
                    self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    parser = argparse.ArgumentParser(description="STRM 中转: 改写 Content-Type 的反向代理")
    parser.add_argument("--host", default=os.environ.get("RELAY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("RELAY_PORT", "8025")))
    parser.add_argument("--token", default=os.environ.get("RELAY_TOKEN", ""))
    args = parser.parse_args()

    server = Server((args.host, args.port), Handler)
    server.token = args.token
    sys.stdout.write(f"[relay] listening on http://{args.host}:{args.port}  token={'on' if args.token else 'off'}\n")
    sys.stdout.write("[relay] 自检: curl \"http://127.0.0.1:%d/health\"\n" % args.port)
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stdout.write("[relay] bye\n")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
