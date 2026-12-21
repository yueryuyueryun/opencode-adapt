"""opencode 适配器：opencode（opencode-ai 1.19.6）是唯一被测框架。

run_item(ctx, item) 统一返回：
    {status, text, raw, latency_ms, usage{input,output,cached}, model_calls,
     tool_stats{search,visit,failed}, error, extra}
status ∈ ok | failed | timeout | error

约定：
  * `text` 是框架给出的**完整最终输出**，不做任何挑行/截断式"取答案"；
    这段原始输出直接作为 pred（不再做抽取），见 runner.py；
  * `raw` 只是 stdout 前 12000 字符，供排查，不参与解析；
  * 框架只和本地网关说话（真实 key 只在网关）；
  * 只挂我们自己的 MCP 工具（search/visit），内置联网工具一律禁用；
  * 每个条目一个干净工作目录（evaluate/runtime/ws/<item_id>）；
  * 框架的 HOME 放在 evaluate/runtime/home_opencode 下，整目录拷走即可复现。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import common

FRAMEWORK = "opencode"


# --------------------------------------------------------------------------- #
# 通用
# --------------------------------------------------------------------------- #
def prepare_ws(cfg, name) -> Path:
    ws = common.runtime_dir(cfg) / "ws" / name
    if ws.exists():
        shutil.rmtree(ws, ignore_errors=True)
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _run(cmd, env, cwd, timeout):
    t0 = time.time()
    try:
        proc = subprocess.Popen(
            cmd, env=env, cwd=str(cwd), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
            out, err = proc.communicate()
            return {"ok": False, "timeout": True, "code": -9, "stdout": out or "",
                    "stderr": err or "", "latency_ms": int((time.time() - t0) * 1000)}
    except FileNotFoundError as exc:
        return {"ok": False, "code": 127, "stdout": "", "stderr": str(exc),
                "latency_ms": int((time.time() - t0) * 1000)}
    return {"ok": code == 0, "timeout": False, "code": code, "stdout": out or "",
            "stderr": err or "", "latency_ms": int((time.time() - t0) * 1000)}


def count_tools(log_path, item_key, since_ts=0.0) -> dict:
    stats = {"search": 0, "visit": 0, "failed": 0, "budget_hit": 0, "cache_hit": 0}
    if not log_path or not Path(log_path).exists():
        return stats
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("item_key") != item_key:
                continue
            if since_ts and float(row.get("ts") or 0) < since_ts:
                continue
            if row.get("tool") == "search":
                stats["search"] += len(row.get("args", {}).get("query") or [])
            elif row.get("tool") == "visit":
                stats["visit"] += len(row.get("args", {}).get("url") or [])
            if not row.get("ok"):
                stats["failed"] += 1
                if row.get("error") == "budget_exhausted":
                    stats["budget_hit"] += 1
            if row.get("cache_hit"):
                stats["cache_hit"] += 1
    return stats


def count_gateway(log_path, item_key, since_ts=0.0) -> dict:
    out = {"calls": 0, "input": 0, "output": 0, "cached": 0}
    if not log_path or not Path(log_path).exists():
        return out
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("item_key") != item_key:
                continue
            if since_ts and float(row.get("ts") or 0) < since_ts:
                continue
            out["calls"] += 1
            usage = row.get("usage") or {}
            for k in ("input", "output", "cached"):
                out[k] += int(usage.get(k) or 0)
    return out


# --------------------------------------------------------------------------- #
# opencode 配置生成（写在 evaluate/runtime/home_opencode 里）
# --------------------------------------------------------------------------- #
def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_opencode_config(cfg) -> Path:
    """生成 opencode 的全局配置（V1 配置格式；chat/completions 兼容层 + 只挂我们的 MCP）。

    provider 用 openai-compatible（@ai-sdk/openai-compatible），协议是
    /v1/chat/completions；模型请求全部走本地网关（占位 key），内置工具全禁，
    仅放行 MCP 的 search / visit；MCP 走 HTTP（127.0.0.1:<mcp_port>/mcp）。
    """
    home = common.framework_home(cfg, FRAMEWORK)
    cfg_dir = home / ".config" / "opencode"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "opencode.json"
    fw = cfg["frameworks"][FRAMEWORK]
    model = cfg["model"]
    rt = cfg["runtime"]
    lim = cfg["limits"]
    provider = fw.get("provider_id") or "gateway"
    mcp_name = rt["mcp_name"]
    mid = model["name"]
    out_tokens = int(fw.get("max_output_tokens") or model.get("max_output_tokens") or 8000)
    ctx_window = int(fw.get("context_window") or 131072)
    tool_timeout_ms = int(lim.get("timeout_s", 900)) * 1000
    # 内置工具一律拒绝（V1 permission 的键是工具名；额外名字无害，防版本差异）
    denied = ["read", "edit", "write", "patch", "multiedit", "apply_patch", "glob",
              "grep", "list", "ls", "bash", "shell", "task", "subagent", "skill",
              "question", "webfetch", "websearch", "lsp", "doom_loop", "todowrite",
              "todoread", "codesearch", "external_directory"]
    perm = {"*": "deny"}
    for name in denied:
        perm[name] = "deny"
    # MCP 工具在 opencode 里的规范名是 <server>_<tool>
    perm[f"{mcp_name}_search"] = "allow"
    perm[f"{mcp_name}_visit"] = "allow"
    doc = {
        "$schema": "https://opencode.ai/config.json",
        "model": f"{provider}/{mid}",
        "small_model": f"{provider}/{mid}",
        "provider": {
            provider: {
                "name": "eval-gateway",
                "npm": "@ai-sdk/openai-compatible",
                "options": {
                    "baseURL": common.openai_base(cfg, FRAMEWORK),
                    "apiKey": "local-gateway",
                    "timeout": tool_timeout_ms,
                    "headerTimeout": 120000,
                    "chunkTimeout": tool_timeout_ms,
                },
                "models": {
                    mid: {
                        "name": mid,
                        "tool_call": True,
                        "temperature": False,
                        "limit": {"context": ctx_window, "output": out_tokens},
                    }
                },
            }
        },
        "agent": {
            "eval": {
                "mode": "primary",
                "model": f"{provider}/{mid}",
                "steps": int(lim.get("max_turns", 40)),
                "permission": perm,
            }
        },
        "permission": perm,
        "mcp": {
            mcp_name: {
                "type": "remote",
                "url": common.mcp_url(cfg, FRAMEWORK),
                "enabled": True,
                "oauth": False,
                "timeout": tool_timeout_ms,
            }
        },
        "autoupdate": False,
        "share": "disabled",
        "tools": {"websearch": False, "webfetch": False},
    }
    _write_atomic(path, json.dumps(doc, ensure_ascii=False, indent=2))
    return path


def prepare_all(cfg) -> dict:
    """重新生成 opencode 的配置文件，返回路径，便于日志留痕。"""
    return {FRAMEWORK: str(write_opencode_config(cfg))}


# --------------------------------------------------------------------------- #
# opencode runner
# --------------------------------------------------------------------------- #
def _opencode_text(events):
    """从 opencode run --format json 的事件流里取最终文本（只留文本，不挑行）。"""
    parts = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "")
        part = ev.get("part") if isinstance(ev.get("part"), dict) else None
        if part is None and isinstance(ev.get("properties"), dict):
            p2 = ev["properties"].get("part")
            part = p2 if isinstance(p2, dict) else None
        if part is not None and str(part.get("type") or "") == "text":
            if etype in ("text", "message.part.updated", "message.part", "part.updated"):
                txt = str(part.get("text") or "")
                if etype == "message.part.updated":
                    # 增量事件：用整段文本覆盖（part.text 是累积的）
                    if parts:
                        parts[-1] = txt
                    else:
                        parts.append(txt)
                else:
                    parts.append(txt)
        elif etype == "text" and isinstance(ev.get("text"), str):
            parts.append(ev["text"])
    return "".join(parts)


def _opencode_error(events):
    for ev in events:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "")
        if etype in ("error", "session.error"):
            err = ev.get("error") or ev.get("properties") or ev
            if isinstance(err, dict):
                d = err.get("data") if isinstance(err.get("data"), dict) else {}
                msg = err.get("message") or d.get("message") or json.dumps(err, ensure_ascii=False)[:300]
            else:
                msg = str(err)
            return str(msg)[:500]
    return ""


def run_opencode(ctx, item):
    cfg, ws, prompt = ctx["cfg"], ctx["ws"], ctx["prompt"]
    fw = cfg["frameworks"][FRAMEWORK]
    bin_path = common.framework_bin(cfg, FRAMEWORK)
    env = common.child_env(cfg, FRAMEWORK)
    home = common.framework_home(cfg, FRAMEWORK)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_DATA_HOME"] = str(home / ".local" / "share")
    env["XDG_STATE_HOME"] = str(home / ".local" / "state")
    env["XDG_CACHE_HOME"] = str(home / ".cache")
    env["TERM"] = "dumb"
    env["OPENCODE_GATEWAY_API_KEY"] = "local-gateway"
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    env["OPENCODE_DISABLE_MODELS_FETCH"] = "1"
    env["OPENCODE_DISABLE_DEFAULT_PLUGINS"] = "1"
    model = cfg["model"]["name"]
    provider = fw.get("provider_id") or "gateway"
    cmd = [bin_path, "run", "--format", "json", "--model",
           f"{provider}/{model}", "--agent", "eval", prompt]
    res = _run(cmd, env, ws, cfg["limits"]["timeout_s"])
    out = {"status": "failed", "text": "", "raw": res["stdout"][:12000],
           "latency_ms": res.get("latency_ms", 0),
           "usage": {"input": 0, "output": 0, "cached": 0}, "error": None, "extra": {}}
    evs = _json_events(res["stdout"])
    out["trace_lines"] = [json.dumps(e, ensure_ascii=False) for e in evs]
    if res.get("timeout"):
        out["status"] = "timeout"
        out["error"] = f"timeout after {cfg['limits']['timeout_s']}s"
        return out
    text = _opencode_text(evs)
    plain = "\n".join(l for l in (res["stdout"] or "").splitlines()
                      if not l.strip().startswith("{"))
    if not text.strip() and plain.strip():
        text = plain.strip()
    out["text"] = text
    err = _opencode_error(evs)
    if not err and not text.strip() and (res["stderr"] or "").strip():
        err = res["stderr"].strip()[-500:]
    if res.get("code", 0) != 0 and not text.strip():
        out["status"] = "error"
        out["error"] = (err or f"opencode exit {res.get('code', 0)}")[:500]
    elif err and not text.strip():
        out["status"] = "error"
        out["error"] = err[:500]
    elif text.strip():
        out["status"] = "ok"
    else:
        out["status"] = "failed"
        out["error"] = (err or "empty text")[:500]
    return out


def _json_events(text):
    """把 stdout 里的 JSONL 事件逐行解析出来（忽略非 JSON 行）。"""
    evs = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            evs.append(json.loads(line))
        except Exception:
            continue
    return evs


RUNNERS = {
    FRAMEWORK: run_opencode,
}
