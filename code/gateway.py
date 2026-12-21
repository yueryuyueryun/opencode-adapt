#!/usr/bin/env python
"""本地模型网关：被测 opencode 的唯一模型出口。

opencode → http://127.0.0.1:<gateway_port>/v1/... → 上游（config.model.base_url）
                                    ↑ 用 config.network.proxy 出网，真实 key 只存在这里

只支持 OpenAI 兼容协议（/v1/chat/completions 原样透传），只做三件事：
换上游地址、注入真实 key、记录用量日志。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import requests

UPSTREAM = os.environ.get("EVAL_UPSTREAM", "").rstrip("/")
API_KEY = os.environ.get("EVAL_API_KEY", "")
FORCE_MODEL = os.environ.get("EVAL_MODEL_NAME", "")
PORT = int(os.environ.get("EVAL_GATEWAY_PORT", "8818"))
PROXY = os.environ.get("EVAL_PROXY", "")
LOG_PATH = os.environ.get("EVAL_GATEWAY_LOG", "")
CURRENT_FILE = os.environ.get("EVAL_CURRENT_FILE", "")
TIMEOUT = float(os.environ.get("EVAL_REQUEST_TIMEOUT_S", "900"))

HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host",
    "content-length", "authorization",
}

PROXIES = {"http": PROXY, "https": PROXY} if PROXY else None
_log_lock = threading.Lock()


def _log(msg):
    print(f"[gateway] {msg}", file=sys.stderr, flush=True)


def current_item():
    if not CURRENT_FILE or not os.path.exists(CURRENT_FILE):
        return {}
    try:
        with open(CURRENT_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def append_log(row):
    if not LOG_PATH:
        return
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with _log_lock, open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception as exc:  # noqa: BLE001
        _log(f"写日志失败: {exc}")


def target_url(path: str) -> str:
    return UPSTREAM + path


def outbound_headers(raw_headers):
    headers = {k: v for k, v in raw_headers.items() if k.lower() not in HOP_HEADERS}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    headers["Accept-Encoding"] = "identity"  # 不要压缩，避免透传时编码错配
    return headers


def normalize_usage(usage):
    if not isinstance(usage, dict):
        return {"input": 0, "output": 0, "cached": 0}
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return {
        "input": usage.get("prompt_tokens") or 0,
        "output": usage.get("completion_tokens") or 0,
        "cached": cached,
    }


def usage_from_sse(body_bytes):
    """流式响应里 usage 常在最后一个事件中；尽力解析。"""
    total = {"input": 0, "output": 0, "cached": 0}
    found = False
    for line in body_bytes.splitlines():
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if payload in (b"", b"[DONE]"):
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
            got = normalize_usage(obj["usage"])
            if any(got.values()):
                total = {k: total[k] + got[k] for k in total}
                found = True
    return total if found else {"input": 0, "output": 0, "cached": 0}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音默认访问日志
        return

    def _handle(self):
        t0 = time.time()
        path = urlsplit(self.path).path
        item = current_item()
        body = b""
        length = int(self.headers.get("content-length") or 0)
        if length:
            body = self.rfile.read(length)
        url = target_url(path)
        if not url:
            self._simple(500, b"upstream not configured")
            return
        try:
            resp = requests.request(
                self.command, url,
                headers=outbound_headers(self.headers),
                data=body if body else None,
                stream=True, timeout=TIMEOUT, proxies=PROXIES,
            )
        except requests.exceptions.ProxyError as exc:
            _log(f"proxy error: {exc}")
            self._simple(502, f"proxy error: {exc}".encode()[:400])
            return
        except Exception as exc:  # noqa: BLE001
            _log(f"upstream error: {exc}")
            self._simple(502, f"upstream error: {exc}".encode()[:400])
            return

        ctype = resp.headers.get("content-type", "")
        self.send_response(resp.status_code)
        for k, v in resp.headers.items():
            if k.lower() in HOP_HEADERS or k.lower() in (
                    "content-type", "content-encoding", "content-length"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Type", ctype or "application/json")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        collected = bytearray()
        try:
            for chunk in resp.iter_content(chunk_size=None):
                if not chunk:
                    continue
                collected.extend(chunk)
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            resp.close()

        usage = {"input": 0, "output": 0, "cached": 0}
        model = ""
        if "text/event-stream" in ctype:
            usage = usage_from_sse(bytes(collected))
        elif collected:
            try:
                data = json.loads(bytes(collected))
                usage = normalize_usage(data.get("usage"))
                model = data.get("model") or ""
            except Exception:
                pass
        append_log({
            "ts": time.time(),
            "framework": item.get("framework", ""),
            "item_key": item.get("item_key", ""),
            "run_id": item.get("run_id", ""),
            "path": path,
            "status": resp.status_code,
            "stream": "text/event-stream" in ctype,
            "latency_ms": int((time.time() - t0) * 1000),
            "model": model,
            "usage": usage,
        })

    def _simple(self, code, payload: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _handle
    do_POST = _handle


def main():
    if not UPSTREAM:
        _log("EVAL_UPSTREAM 未设置，无法启动")
        return 2
    if PROXY:
        _log(f"出网代理: {PROXY}")
    _log(f"监听 127.0.0.1:{PORT} → {UPSTREAM}")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
