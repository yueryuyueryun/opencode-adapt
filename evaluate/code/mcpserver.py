#!/usr/bin/env python
"""MCP 工具服务：把 search / visit 暴露给被测框架 opencode。

  http :  <python> mcpserver.py --http          （opencode 用，常驻 127.0.0.1:<mcp_port>）

预算、日志、超时全部由环境变量给（common.service_env 注入）：
  EVAL_MAX_TOOL_CALLS                单条 item 的工具预算（search 与 visit 合计计数）
  EVAL_TOOL_TIMEOUT                  单次工具调用硬超时（秒）
  EVAL_TOOLS_LOG                     每次调用追加一行 JSON
  EVAL_ITEM_KEY / EVAL_ITEM_KEY_FILE 当前条目；key 变化即重置预算与缓存
  EVAL_MCP_NAME / EVAL_MCP_PORT      服务名与 --http 端口
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tools  # noqa: E402

MAX_TOOL_CALLS = int(os.environ.get("EVAL_MAX_TOOL_CALLS", "40"))
TOOL_TIMEOUT = float(os.environ.get("EVAL_TOOL_TIMEOUT", "150"))
LOG_PATH = os.environ.get("EVAL_TOOLS_LOG", "")
KEY_FILE = os.environ.get("EVAL_ITEM_KEY_FILE", "")
FRAMEWORK = os.environ.get("EVAL_FRAMEWORK", "")
ITEM_KEY = os.environ.get("EVAL_ITEM_KEY", "")
MCP_NAME = os.environ.get("EVAL_MCP_NAME", "evaltools")
MAX_CHARS = int(os.environ.get("EVAL_MAX_CONTENT_CHARS", "20000"))

STATE = {"search": 0, "visit": 0, "failed": 0, "budget_hit": 0, "cache_hit": 0}


def _used():
    """已用的工具次数：search + visit 合并计数。"""
    return STATE["search"] + STATE["visit"]
_CACHE: dict = {}
_lock = threading.Lock()


class ToolTimeout(Exception):
    pass


def _log(msg):
    print(f"[mcptools] {msg}", file=sys.stderr, flush=True)


def _guard(fn, timeout):
    box = {}

    def run():
        try:
            box["v"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["e"] = exc

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(float(timeout))
    if th.is_alive():
        raise ToolTimeout()
    if "e" in box:
        raise box["e"]
    return box.get("v")


def _sync_item():
    """常驻进程复用：条目 key 变化就重置预算与缓存。"""
    global ITEM_KEY
    if not KEY_FILE or not os.path.exists(KEY_FILE):
        return
    try:
        with open(KEY_FILE, "r", encoding="utf-8") as fh:
            key = fh.read().strip()
    except Exception:
        return
    if key and key != ITEM_KEY:
        ITEM_KEY = key
        STATE.update({"search": 0, "visit": 0, "failed": 0, "budget_hit": 0, "cache_hit": 0})
        _CACHE.clear()
        _log(f"切换条目 {key}，预算已重置")


def _append_log(row):
    if not LOG_PATH:
        return
    key = row.get("item_key") or ITEM_KEY or ""
    row.setdefault("framework", FRAMEWORK or (key.split(":")[0] if ":" in key else ""))
    row.setdefault("item_key", ITEM_KEY)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with _lock, open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception as exc:  # noqa: BLE001
        _log(f"写日志失败: {exc}")


def _as_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("["):
            try:
                got = json.loads(s)
                if isinstance(got, list):
                    return got
            except Exception:
                pass
        return [s]
    return []


def tool_search(query, top_k=None, budget=True):
    _sync_item()
    queries = [q for q in _as_list(query) if q]
    if not queries:
        return {"ok": False, "error": "empty_query"}
    if budget and _used() + len(queries) > MAX_TOOL_CALLS:
        STATE["budget_hit"] += 1
        _append_log({"tool": "search", "ts": time.time(), "ok": False,
                     "args": {"query": queries}, "error": "budget_exhausted",
                     "budget": {"used": _used(), "max": MAX_TOOL_CALLS}})
        return {"ok": False, "error": "budget_exhausted",
                "budget": {"used": _used(), "max": MAX_TOOL_CALLS}}
    top_k = int(top_k or os.environ.get("EVAL_SEARCH_TOP_K", "10"))
    t0 = time.time()
    results, errors = [], []
    try:
        for q in queries:
            res = _guard(lambda q=q: tools.search(q, top_k), TOOL_TIMEOUT)
            if res.get("ok"):
                results.append(res)
            else:
                errors.append({"query": q, "error": res.get("error")})
    except ToolTimeout:
        errors.append({"error": "tool_timeout"})
    latency = int((time.time() - t0) * 1000)
    STATE["search"] += len(queries)
    ok = bool(results)
    if not ok:
        STATE["failed"] += 1
    payload = {
        "ok": ok,
        "query": queries[0] if len(queries) == 1 else queries,
        "provider": os.environ.get("EVAL_SEARCH_PROVIDER", "serper"),
        "results": results[0]["results"] if len(results) == 1 else results,
        "budget": {"used": _used(), "max": MAX_TOOL_CALLS},
    }
    if not ok:
        payload["error"] = (errors[0].get("error") if errors else "search_failed")
        payload["errors"] = errors
    _append_log({"tool": "search", "ts": time.time(), "ok": ok,
                 "args": {"query": queries, "top_k": top_k},
                 "latency_ms": latency, "n_results": sum(len(r.get("results") or []) for r in results),
                 "error": payload.get("error")})
    return payload


def tool_visit(url, goal="", budget=True):
    _sync_item()
    urls = [u for u in _as_list(url) if u]
    if not urls:
        return {"ok": False, "error": "empty_url"}
    if budget and _used() + len(urls) > MAX_TOOL_CALLS:
        STATE["budget_hit"] += 1
        _append_log({"tool": "visit", "ts": time.time(), "ok": False,
                     "args": {"url": urls, "goal": goal}, "error": "budget_exhausted",
                     "budget": {"used": _used(), "max": MAX_TOOL_CALLS}})
        return {"ok": False, "error": "budget_exhausted",
                "budget": {"used": _used(), "max": MAX_TOOL_CALLS}}
    target = urls[0] if len(urls) == 1 else urls
    cache_key = json.dumps([target, goal], ensure_ascii=False)
    if cache_key in _CACHE:
        STATE["cache_hit"] += 1
        _append_log({"tool": "visit", "ts": time.time(), "ok": True,
                     "args": {"url": urls, "goal": goal}, "cache_hit": True})
        return _CACHE[cache_key]

    t0 = time.time()
    err = None
    page, extracted = {}, {}
    try:
        page = _guard(lambda: tools.visit_fetch(target if isinstance(target, str) else target[0]),
                      TOOL_TIMEOUT)
        if page.get("ok"):
            extracted = _guard(lambda: tools.extract(page.get("text", ""), goal), TOOL_TIMEOUT)
    except ToolTimeout:
        err = "tool_timeout"
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"[:300]
    latency = int((time.time() - t0) * 1000)
    STATE["visit"] += len(urls)

    ok = bool(page.get("ok"))
    if not ok:
        STATE["failed"] += 1
    evidence = (extracted or {}).get("evidence") or ""
    summary = (extracted or {}).get("summary") or ""
    if ok:
        if not (evidence or summary):
            # 抽取模型不可用时，直接给正文摘要，保证 visit 仍有可用信息
            raw_text = (page.get("text") or "").strip()
            evidence = raw_text[:1200]
            summary = raw_text[:300]
            result_note = "extract_unavailable"
        else:
            result_note = None
        content = (
            f"The useful information in {target} for user goal {goal} as follows:\n\n"
            f"Evidence in page:\n{evidence}\n\nSummary:\n{summary}\n"
        )[: MAX_CHARS * 4]
    else:
        content = (
            f"The useful information in {target} for user goal {goal} as follows:\n\n"
            f"Evidence in page:\nThe webpage content could not be accessed "
            f"({err or page.get('error') or 'unknown'}).\n\n"
            f"Summary:\nNo information is available from this URL; try another result.\n"
        )
    result = {
        "ok": ok,
        "url": urls[0] if isinstance(url, str) else urls,
        "final_url": page.get("final_url"),
        "status": page.get("status"),
        "title": page.get("title", ""),
        "content": content,
        "truncated": len(page.get("text") or "") > MAX_CHARS,
        "extractor": page.get("extractor") or "",
        "budget": {"used": _used(), "max": MAX_TOOL_CALLS},
    }
    if not ok:
        result["error"] = err or page.get("error") or "visit_failed"
    else:
        if result_note:
            result["extract"] = result_note
        _CACHE[cache_key] = result
    _append_log({"tool": "visit", "ts": time.time(), "ok": ok,
                 "args": {"url": urls, "goal": goal},
                 "latency_ms": latency, "bytes": len(page.get("text") or ""),
                 "final_url": page.get("final_url"), "title": page.get("title", ""),
                 "extractor": page.get("extractor"), "error": result.get("error")})
    return result


# --------------------------------------------------------------------------- #
# MCP 装配
# --------------------------------------------------------------------------- #
def build_mcp():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP(MCP_NAME)

    @mcp.tool()
    def search(query: str, top_k: int = 10) -> dict:
        """Google search. Returns ranked results with title/url/snippet."""
        return tool_search(query, top_k)

    @mcp.tool()
    def visit(url: str, goal: str = "") -> dict:
        """Open a URL and return evidence relevant to the goal."""
        return tool_visit(url, goal)

    return mcp


def selftest() -> int:
    q = os.environ.get("EVAL_SELFTEST_QUERY", "python programming language")
    print(f"[selftest] search: {q}", flush=True)
    s = tool_search(q, 5, budget=False)
    if not s.get("ok"):
        print(f"[selftest][FAIL] search: {s}", flush=True)
        return 1
    print(f"[selftest] search ok, n={len(s.get('results') or [])}", flush=True)
    # 搜索结果的首条不一定可抓（YouTube 等常被墙/需 JS），按顺序多试几个
    cands = [r.get("url") for r in (s.get("results") or []) if r.get("url")]
    cands = cands[:5] + ["https://www.python.org"]
    last_err = "no candidate url"
    for url in cands:
        print(f"[selftest] visit: {url}", flush=True)
        v = tool_visit(url, "what is this page about", budget=False)
        if v.get("ok") and len(v.get("content") or "") >= 200:
            print(f"[selftest] visit ok, title={v.get('title')!r}, "
                  f"content={len(v.get('content') or '')} chars", flush=True)
            return 0
        last_err = v.get("error") or f"content too short ({len(v.get('content') or '')} chars)"
    print(f"[selftest][FAIL] visit: {last_err}", flush=True)
    return 1


def main(argv) -> int:
    if "--selftest" in argv:
        return selftest()
    mcp = build_mcp()
    if "--http" in argv:
        host = os.environ.get("EVAL_MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("EVAL_MCP_PORT", "8790"))
        mcp.settings.host = host
        mcp.settings.port = port
        _log(f"HTTP 模式 {host}:{port} name={MCP_NAME}")
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
