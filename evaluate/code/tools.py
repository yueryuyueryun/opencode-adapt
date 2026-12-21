"""search / visit 两个工具的原语实现（自包含，不依赖 evaluate/ 之外的任何代码）。

* search: Serper Google 搜索（endpoint / key / top_k 全部来自环境变量，由 common.service_env 注入）
* visit : Jina Reader 抓取网页（r.jina.ai，返回 Markdown）→ 抽取模型按 goal 提炼证据；
          Jina 不可用时回退本地抓取（trafilatura → readability → bs4 → 去标签）
* 所有出网请求都显式带 EVAL_PROXY（配置里的代理）
"""

from __future__ import annotations

import json
import os
import re
import time

import requests

DEFAULT_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

EXTRACTOR_PROMPT = """You are given a webpage's text and a research goal.
Extract only the information relevant to the goal. Reply with strict JSON:
{{"rational": "why this content helps or not", "evidence": "verbatim quotes with numbers/dates/names", "summary": "1-3 sentence answer-oriented summary"}}
If the page does not help, set evidence and summary to "".
GOAL: {goal}
WEBPAGE TEXT:
{content}
"""

BAD_MARKERS = ("Failed to read page", "could not be accessed",
               "Invalid or does not contain", "no information is available")


def _env(name, default=""):
    return os.environ.get(name, default)


def proxies():
    p = _env("EVAL_PROXY")
    return {"http": p, "https": p} if p else None


def _log(msg):
    print(f"[tools] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #
def search(query: str, top_k: int | None = None) -> dict:
    endpoint = _env("EVAL_SEARCH_ENDPOINT", "https://google.serper.dev/search")
    key = _env("EVAL_SEARCH_KEY")
    provider = _env("EVAL_SEARCH_PROVIDER", "serper")
    top_k = int(top_k or _env("EVAL_SEARCH_TOP_K", "10"))
    top_k = max(1, min(top_k, 10))
    timeout = float(_env("EVAL_SEARCH_TIMEOUT", "20"))
    if not key:
        return {"ok": False, "query": query, "error": "missing_search_key"}

    payload = {"q": query, "num": top_k,
               "gl": _env("EVAL_SEARCH_COUNTRY", "en") or "en"}
    last_err = ""
    for attempt in range(3):
        try:
            resp = requests.post(
                endpoint, headers={"X-API-KEY": key, "Content-Type": "application/json"},
                json=payload, timeout=timeout, proxies=proxies(),
            )
            if resp.status_code >= 500 or resp.status_code == 429:
                last_err = f"http_{resp.status_code}"
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                return {"ok": False, "query": query, "error": f"http_{resp.status_code}",
                        "detail": resp.text[:200]}
            data = resp.json() or {}
            organic = data.get("organic") or []
            rows = []
            for i, item in enumerate(organic[:top_k]):
                rows.append({
                    "rank": i + 1,
                    "title": (item.get("title") or "").strip(),
                    "url": item.get("link") or "",
                    "snippet": (item.get("snippet") or "").strip(),
                })
            return {"ok": bool(rows), "query": query, "provider": provider,
                    "count": len(rows), "results": rows,
                    "error": None if rows else "no_results"}
        except requests.exceptions.ProxyError as exc:
            last_err = f"proxy_error: {exc}"[:200]
            time.sleep(1.5 * (attempt + 1))
        except requests.exceptions.Timeout:
            last_err = "timeout"
            time.sleep(1.5 * (attempt + 1))
        except requests.exceptions.RequestException as exc:
            last_err = f"request_error: {exc}"[:200]
            time.sleep(1.5 * (attempt + 1))
    return {"ok": False, "query": query, "error": last_err or "search_failed"}


# --------------------------------------------------------------------------- #
# visit：抓取
# --------------------------------------------------------------------------- #
def _decode(raw: bytes, resp) -> str:
    enc = resp.encoding
    if not enc or enc.lower() in ("iso-8859-1", "ascii"):
        enc = resp.apparent_encoding or "utf-8"
    try:
        return raw.decode(enc, errors="replace")
    except Exception:
        return raw.decode("utf-8", errors="replace")


def _extract_text(html: str, url: str):
    try:
        import trafilatura
        txt = trafilatura.extract(html, url=url, include_comments=False,
                                  include_tables=True, favor_recall=True)
        if txt and len(txt.strip()) >= 200:
            return txt.strip(), "trafilatura"
    except Exception as exc:  # noqa: BLE001
        _log(f"trafilatura: {exc}")
    try:
        from readability import Document
        from bs4 import BeautifulSoup
        html2 = Document(html).summary()
        txt = BeautifulSoup(html2, "lxml").get_text("\n")
        txt = re.sub(r"\n{2,}", "\n", txt).strip()
        if len(txt) >= 200:
            return txt, "readability"
    except Exception:
        pass
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
            tag.decompose()
        txt = re.sub(r"[ \t\xa0]+", " ", soup.get_text("\n"))
        txt = re.sub(r"\n\s*\n+", "\n\n", txt).strip()
        if len(txt) >= 200:
            return txt, "bs4"
    except Exception:
        pass
    txt = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", html)
    txt = re.sub(r"(?s)<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip(), "raw"


class _Retryable(Exception):
    """可重试的抓取失败（超时 / 连接失败 / 5xx）。"""


def _fetch_attempt(url, headers, connect, read_timeout, max_bytes, deadline, out):
    with requests.get(url, headers=headers, timeout=(connect, read_timeout),
                      proxies=proxies(), allow_redirects=True, stream=True) as resp:
        out["status"] = resp.status_code
        out["final_url"] = str(resp.url)
        if resp.status_code >= 500:
            raise _Retryable(f"http_{resp.status_code}")
        if resp.status_code >= 400:
            out["error"] = f"http_{resp.status_code}"
            return out
        ctype = (resp.headers.get("content-type") or "").lower()
        if "pdf" in ctype or "application/octet-stream" in ctype:
            out["error"] = "pdf_not_supported"
            return out
        buf = bytearray()
        timed_out = False
        for chunk in resp.iter_content(65536):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) >= max_bytes:
                break
            if time.time() > deadline:
                timed_out = True
                break
    raw = bytes(buf[:max_bytes])
    out["bytes"] = len(raw)
    if timed_out:
        raise _Retryable("timeout")
    html = _decode(raw, resp)
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    if m:
        out["title"] = re.sub(r"\s+", " ", m.group(1)).strip()
    text, extractor = _extract_text(html, out["final_url"])
    out["text"] = text
    out["extractor"] = extractor
    out["ok"] = len(text.strip()) >= 50
    if not out["ok"]:
        out["error"] = "empty_content"
    return out


# --------------------------------------------------------------------------- #
# visit 主通道：Jina Reader（参考 drsfuzz model/WebSailor/src/tool_visit.py）
# --------------------------------------------------------------------------- #
_MD_IMG = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def _strip_md_links(text: str) -> str:
    """去掉 markdown 图片/链接，只留可见文字（与 drsfuzz 的 _strip_markdown_links_for_prompt 一致）。"""
    text = _MD_IMG.sub(r"\1", text or "")
    return _MD_LINK.sub(r"\1", text)


def _jina_conf():
    return {
        "endpoint": _env("EVAL_JINA_ENDPOINT", "https://r.jina.ai/"),
        "key": _env("EVAL_JINA_KEY"),
        "proxy": _env("EVAL_JINA_PROXY") or _env("EVAL_PROXY"),
        "connect": float(_env("EVAL_JINA_CONNECT_TIMEOUT", "10")),
        "read": float(_env("EVAL_JINA_READ_TIMEOUT", "60")),
        "retries": max(1, int(_env("EVAL_JINA_RETRIES", "3"))),
    }


def _jina_title(text: str) -> str:
    """Jina 返回的正文形如 "Title: xxx\n\nURL Source: ..."，取第一行 Title。"""
    for line in (text or "").splitlines()[:5]:
        if line.strip().lower().startswith("title:"):
            return line.split(":", 1)[1].strip()
    return ""


def jina_read(url: str) -> dict:
    """用 Jina Reader 读取网页：GET {endpoint}{url}，Bearer key，连接 10s / 读取 60s，
    最多 3 次尝试（与 drsfuzz 的 jina_readpage 一致）。返回结构同 fetch()。"""
    cfg = _jina_conf()
    out = {"ok": False, "url": url, "final_url": url, "status": None, "title": "",
           "text": "", "extractor": "jina", "bytes": 0, "error": None}
    if not cfg["key"]:
        out["error"] = "jina_no_key"
        return out
    target = cfg["endpoint"].rstrip("/") + "/" + url
    headers = {"Authorization": f"Bearer {cfg['key']}", "Accept": "text/plain"}
    px = {"http": cfg["proxy"], "https": cfg["proxy"]} if cfg["proxy"] else None
    last = None
    for attempt in range(1, cfg["retries"] + 1):
        try:
            resp = requests.get(target, headers=headers, proxies=px,
                                timeout=(cfg["connect"], cfg["read"]), allow_redirects=True)
            if resp.status_code >= 400:
                snippet = (resp.text or "")[:200].replace("\n", " ")
                last = f"http_{resp.status_code}: {snippet}"
                if resp.status_code in (401, 403, 402):  # key/额度问题，重试没意义
                    break
            else:
                text = resp.text or ""
                if not text.strip():
                    last = "empty_content"
                else:
                    title = _jina_title(text)
                    out.update(ok=True, status=resp.status_code, title=title,
                               text=_strip_md_links(text), bytes=len(text.encode()),
                               error=None)
                    return out
        except requests.exceptions.Timeout:
            last = "timeout"
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectionError) as exc:
            last = f"proxy_error: {exc}"[:200]
        except requests.exceptions.RequestException as exc:
            last = f"request_error: {exc}"[:200]
            break
        except Exception as exc:  # noqa: BLE001
            last = f"unexpected: {exc}"[:200]
            break
        if attempt < cfg["retries"]:
            time.sleep(2.0 * attempt)
    out["error"] = last or "jina_failed"
    return out


def visit_fetch(url: str) -> dict:
    """visit 的取页入口：默认走 Jina，失败且允许时回退本地抓取。"""
    backend = _env("EVAL_VISIT_BACKEND", "jina").strip().lower()
    fallback = _env("EVAL_VISIT_FALLBACK_LOCAL", "1").strip().lower() not in ("0", "false", "no", "off")
    if backend == "local":
        return fetch(url)
    page = jina_read(url)
    if page.get("ok"):
        return page
    if fallback:
        _log(f"jina 取页失败（{page.get('error')}），回退本地抓取：{url}")
        local = fetch(url)
        local["fallback_from"] = "jina"
        local["jina_error"] = page.get("error")
        return local
    return page


def fetch(url: str) -> dict:
    """抓取网页正文。超时参数与 drsfuzz 的 visit 对齐：连接 10s / 读取 60s、
    最多 3 次尝试（只重试超时、连接失败、5xx），整体不超过 total_timeout_s。"""
    read_timeout = float(_env("EVAL_FETCH_TIMEOUT", "60"))
    connect = float(_env("EVAL_FETCH_CONNECT_TIMEOUT", "10"))
    total_s = float(_env("EVAL_FETCH_TOTAL_S", "180"))
    attempts = max(1, int(_env("EVAL_FETCH_ATTEMPTS", "3")))
    max_bytes = int(_env("EVAL_FETCH_MAX_BYTES", str(3 * 1024 * 1024)))
    headers = {
        "User-Agent": _env("EVAL_UA") or DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    out = {"ok": False, "url": url, "final_url": url, "status": None, "title": "",
           "text": "", "extractor": None, "bytes": 0, "error": None}
    if url.lower().split("?")[0].endswith(".pdf"):
        out["error"] = "pdf_not_supported"
        return out
    deadline = time.time() + total_s
    last_err = None
    for attempt in range(1, attempts + 1):
        left = deadline - time.time()
        if left <= 1:
            last_err = last_err or "timeout"
            break
        try:
            return _fetch_attempt(url, headers, min(connect, left), min(read_timeout, left),
                                  max_bytes, deadline, out)
        except _Retryable as exc:
            last_err = str(exc)
            out["text"], out["title"], out["ok"] = "", "", False
            if attempt < attempts and deadline - time.time() > 2:
                time.sleep(min(2.0 * attempt, max(0.0, deadline - time.time())))
                continue
            break
        except requests.exceptions.Timeout:
            last_err = "timeout"
            if attempt < attempts and deadline - time.time() > 2:
                time.sleep(min(2.0 * attempt, max(0.0, deadline - time.time())))
                continue
            break
        except requests.exceptions.ProxyError as exc:
            last_err = f"proxy_error: {exc}"[:200]
            if attempt < attempts and deadline - time.time() > 2:
                continue
            break
        except requests.exceptions.ConnectionError as exc:
            last_err = f"connect_error: {exc}"[:200]
            if attempt < attempts and deadline - time.time() > 2:
                continue
            break
        except requests.exceptions.RequestException as exc:
            last_err = f"request_error: {exc}"[:200]
            break
        except Exception as exc:  # noqa: BLE001
            last_err = f"unexpected: {exc}"[:200]
            break
    out["error"] = last_err or "timeout"
    return out


# --------------------------------------------------------------------------- #
# visit：调用抽取模型
# --------------------------------------------------------------------------- #
def _extractor_cfg():
    base = _env("EVAL_EXTRACTOR_BASE") or _env("EVAL_UPSTREAM")
    model = _env("EVAL_EXTRACTOR_MODEL") or _env("EVAL_MODEL_NAME")
    key = _env("EVAL_EXTRACTOR_KEY") or _env("EVAL_API_KEY")
    return base.rstrip("/"), model, key


def extract(text: str, goal: str = "") -> dict:
    """让（抽取）模型从正文里提炼与 goal 相关的证据。失败时退回截断原文。"""
    chars = int(_env("EVAL_MAX_CONTENT_CHARS", "20000"))
    body = (text or "")[:chars]
    if len(text or "") > chars:
        body += "\n\n[... 正文已截断 ...]"
    base, model, key = _extractor_cfg()
    if not base or not model:
        return {"ok": True, "evidence": "", "summary": body[:800],
                "raw": "", "truncated": True}
    prompt = EXTRACTOR_PROMPT.format(goal=goal or "find evidence answering the question",
                                     content=body)
    payload = {"model": model, "temperature": 0.0, "stream": False,
               "max_tokens": int(_env("EVAL_EXTRACTOR_MAX_TOKENS", "3000")),
               "messages": [{"role": "user", "content": prompt}]}
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    timeout = float(_env("EVAL_EXTRACTOR_TIMEOUT", "120"))
    tries = int(_env("EVAL_EXTRACTOR_RETRIES", "2"))
    last = ""
    for _ in range(max(1, tries)):
        try:
            resp = requests.post(base + "/v1/chat/completions", headers=headers,
                                 json=payload, timeout=timeout, proxies=proxies())
            if resp.status_code >= 400:
                last = f"http_{resp.status_code}: {resp.text[:200]}"
                continue
            data = resp.json() or {}
            raw = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            parsed = _parse_json(raw)
            if parsed:
                return {"ok": True, "evidence": parsed.get("evidence", ""),
                        "summary": parsed.get("summary", ""), "raw": raw[:4000],
                        "truncated": False}
            last = "parse_failed"
        except requests.exceptions.RequestException as exc:
            last = str(exc)[:200]
    _log(f"抽取失败({last})，退回原文摘要")
    return {"ok": True, "evidence": "", "summary": body[:800], "raw": last,
            "truncated": True}


def _parse_json(raw: str):
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def is_bad_page(text: str) -> bool:
    return bool(text) and any(m in text[:400] for m in BAD_MARKERS)
