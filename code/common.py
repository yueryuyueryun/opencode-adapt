"""配置中心：加载 config.json、解析路径、统一代理与子进程环境。

设计约束（对应需求）：
  * 目录全部相对 evaluate/ 根目录推导（ROOT = 本文件上两级），代码里不出现绝对路径；
  * 解释器默认取当前 Python（sys.executable），可用 config.runtime.python 覆盖；
  * 框架可执行文件只写名字（如 "opencode"），运行时依次在 runtime/npm-global/bin、
    PATH 里查找，也可在 config 里写相对/绝对路径；
  * 所有对外的 HTTP(S) 请求都经过 config.network.proxy：既写进 os.environ，
    也写进每个子进程（网关 / MCP / 框架进程）的环境。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # evaluate/
CODE = ROOT / "code"
DEFAULT_CONFIG = CODE / "config.json"

PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^{}]*))?\}")
_INTERP_PASSES = 5


# --------------------------------------------------------------------------- #
# 配置加载
# --------------------------------------------------------------------------- #
def _interp(value):
    if isinstance(value, dict):
        return {k: (v if k.startswith("_") else _interp(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_interp(v) for v in value]
    if not isinstance(value, str):
        return value

    def repl(m):
        name, default = m.group(1), m.group(2)
        return os.environ.get(name, default if default is not None else "")

    # 多趟展开：支持嵌套默认值 ${A:-${B}}（内层先展开）
    text = value
    for _ in range(_INTERP_PASSES):
        nxt = _ENV_RE.sub(repl, text)
        if nxt == text:
            break
        text = nxt
    return text


def _apply_override(cfg, item):
    """--set a.b=c 形式；值尽力转成 int/float/bool。"""
    if "=" not in item:
        raise SystemExit(f"--set 需要 key=value 形式: {item!r}")
    key, raw = item.split("=", 1)
    parts = [p for p in key.split(".") if p]
    cur = cfg
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    if raw.lower() in ("true", "false"):
        val = raw.lower() == "true"
    else:
        try:
            val = int(raw)
        except ValueError:
            try:
                val = float(raw)
            except ValueError:
                val = raw
    cur[parts[-1]] = val


def load(path=None, overrides=()) -> dict:
    cfg_path = Path(path or os.environ.get("EVAL_CONFIG") or DEFAULT_CONFIG).expanduser()
    if not cfg_path.is_absolute():
        cfg_path = (ROOT / cfg_path)
    if not cfg_path.exists():
        raise SystemExit(f"找不到配置文件: {cfg_path}")
    with open(cfg_path, "r", encoding="utf-8") as fh:
        cfg = _interp(json.load(fh))
    for item in overrides:
        _apply_override(cfg, item)
    cfg["_config_path"] = str(cfg_path)
    _normalize(cfg)
    return cfg


def _normalize(cfg):
    rt = cfg.setdefault("runtime", {})
    rt.setdefault("python", "")
    rt.setdefault("gateway_port", 8818)
    rt.setdefault("mcp_port", 8820)
    rt.setdefault("mcp_name", "evaltools")
    paths = cfg.setdefault("paths", {})
    paths.setdefault("input_dir", "input")
    paths.setdefault("output_dir", "output")
    paths.setdefault("runtime_dir", "runtime")
    cfg.setdefault("network", {})
    cfg.setdefault("limits", {})
    cfg.setdefault("tools", {})
    cfg.setdefault("frameworks", {}).setdefault("enabled", [])


def check(cfg) -> list:
    """返回问题列表；空列表表示通过。"""
    bad = []
    model = cfg.get("model") or {}
    if not model.get("name"):
        bad.append("model.name 为空")
    if not model.get("api_key"):
        bad.append("model.api_key 为空")
    if not model.get("base_url"):
        bad.append("model.base_url 为空")
    for port_key in (("runtime", "gateway_port"), ("runtime", "mcp_port")):
        port = (cfg.get(port_key[0]) or {}).get(port_key[1])
        try:
            if not (0 < int(port) < 65536):
                raise ValueError
        except (TypeError, ValueError):
            bad.append(f"{'.'.join(port_key)} 非法: {port!r}")
    for name in cfg["frameworks"]["enabled"]:
        if name != "opencode":
            bad.append(f"不支持的框架: {name}（本版本只评测 opencode）")
            continue
        for p in framework_ports(cfg, name):
            try:
                if not (0 < int(p) < 65536):
                    raise ValueError
            except (TypeError, ValueError):
                bad.append(f"frameworks.{name} 端口非法: {p!r}")
    if not python_bin(cfg) or not Path(python_bin(cfg)).exists():
        bad.append(f"找不到 python 解释器: {python_bin(cfg)}")
    return bad


# --------------------------------------------------------------------------- #
# 路径 / 可执行文件 / 代理
# --------------------------------------------------------------------------- #
def path_of(cfg, key, default=""):
    raw = (cfg.get("paths") or {}).get(key, default) or default
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (ROOT / p)


def eval_root(cfg=None) -> Path:
    return ROOT


def output_dir(cfg) -> Path:
    return path_of(cfg, "output_dir", "output")


def input_dir(cfg) -> Path:
    return path_of(cfg, "input_dir", "input")


def runtime_dir(cfg) -> Path:
    return path_of(cfg, "runtime_dir", "runtime")


def services_dir(cfg, framework=None) -> Path:
    """服务日志/状态目录（opencode 单框架版：固定 output/_services）。"""
    base = output_dir(cfg) / "_services"
    return base / str(framework) if framework else base


def framework_ports(cfg, framework):
    """端口：本地网关 + MCP(http)，取自 frameworks.<name> 或 runtime 默认值。"""
    rt = cfg.get("runtime") or {}
    fw = (cfg.get("frameworks") or {}).get(framework) or {}
    gw = int(fw.get("gateway_port") or int(rt.get("gateway_port", 8818)))
    mcp = int(fw.get("mcp_port") or int(rt.get("mcp_port", 8820)))
    return gw, mcp


def openai_base(cfg, framework=None) -> str:
    port = (framework_ports(cfg, framework)[0] if framework
            else int((cfg.get("runtime") or {}).get("gateway_port", 8818)))
    return f"http://127.0.0.1:{port}/v1"


def mcp_url(cfg, framework=None) -> str:
    port = (framework_ports(cfg, framework)[1] if framework
            else int((cfg.get("runtime") or {}).get("mcp_port", 8820)))
    return f"http://127.0.0.1:{port}/mcp"


def python_bin(cfg) -> str:
    """解释器：config.runtime.python（相对 evaluate/ 根目录）或当前解释器。"""
    raw = (cfg.get("runtime") or {}).get("python") or ""
    if not raw:
        return sys.executable
    p = Path(raw).expanduser()
    return str(p if p.is_absolute() else (ROOT / p))


def _as_path(value):
    p = Path(value).expanduser()
    return p if p.is_absolute() else (ROOT / p)


def npm_prefix(cfg) -> Path:
    """Node 全局包的安装前缀（默认 evaluate/runtime/npm-global）。"""
    raw = (cfg.get("runtime") or {}).get("npm_prefix") or "runtime/npm-global"
    return _as_path(raw)


def framework_bin(cfg, name) -> str:
    """按 config → <npm_prefix>/bin → PATH 的顺序找一个可执行文件。"""
    fw = (cfg.get("frameworks") or {}).get(name) or {}
    raw = fw.get("bin") or name
    cand = _as_path(raw)
    if os.sep in str(raw) or raw.startswith("."):
        return str(cand)
    local = npm_prefix(cfg) / "bin" / raw
    if local.exists():
        return str(local)
    found = shutil.which(raw)
    return found or str(local)


def framework_home(cfg, name) -> Path:
    fw = (cfg.get("frameworks") or {}).get(name) or {}
    home = fw.get("home") or f"runtime/home_{name}"
    return _as_path(home)


def node_bin_dir(cfg) -> Path | None:
    """便携 Node 的 bin 目录（runtime.node_dir，默认 runtime/node）。"""
    rt = cfg.get("runtime") or {}
    cand = rt.get("node_dir") or "runtime/node"
    p = _as_path(cand)
    p = p / "bin"
    return p if (p / "node").exists() else None


def proxy_of(cfg) -> str:
    return (cfg.get("network") or {}).get("proxy") or ""


def no_proxy_of(cfg) -> str:
    return (cfg.get("network") or {}).get("no_proxy") or "127.0.0.1,localhost,::1"


def proxies(cfg):
    p = proxy_of(cfg)
    return {"http": p, "https": p} if p else None


def apply_proxy_env(cfg, env=None):
    """把配置里的代理写进环境（本进程或给定 env dict），所有出网请求都走它。"""
    target = os.environ if env is None else env
    proxy = proxy_of(cfg)
    for k in PROXY_KEYS:
        if proxy:
            target[k] = proxy
        else:
            target.pop(k, None)
    for k in NO_PROXY_KEYS:
        target[k] = no_proxy_of(cfg)
    return target


def _base_env(cfg):
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/root"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    }
    apply_proxy_env(cfg, env)
    return env


def _max_tool_calls(lim):
    """工具预算：新版用 limits.max_tool_calls（search+visit 合计），旧配置回退为两者之和。"""
    if "max_tool_calls" in lim:
        return int(lim["max_tool_calls"])
    return int(lim.get("max_search", 20)) + int(lim.get("max_visit", 20))


def service_env(cfg, extra=None, framework=None) -> dict:
    """起网关 / MCP 服务用的环境；两个服务都只认这些 EVAL_* 变量。"""
    env = _base_env(cfg)
    model = cfg.get("model") or {}
    rt = cfg.get("runtime") or {}
    lim = cfg.get("limits") or {}
    tools = cfg.get("tools") or {}
    search = tools.get("search") or {}
    visit = tools.get("visit") or {}
    ext = tools.get("extractor") or {}
    svc = services_dir(cfg, framework)
    gw_port, mcp_port = framework_ports(cfg, framework) if framework else (
        int(rt.get("gateway_port", 8818)), int(rt.get("mcp_port", 8820)))
    env.update({
        "EVAL_UPSTREAM": model.get("base_url", ""),
        "EVAL_API_KEY": model.get("api_key", ""),
        "EVAL_MODEL_NAME": model.get("name", ""),
        "EVAL_MAX_OUTPUT_TOKENS": str(model.get("max_output_tokens", 8000)),
        "EVAL_TEMPERATURE": str(model.get("temperature", 0.0)),
        "EVAL_REQUEST_TIMEOUT_S": str(model.get("request_timeout_s", 900)),
        "EVAL_PROXY": proxy_of(cfg),
        "EVAL_NO_PROXY": no_proxy_of(cfg),
        "EVAL_GATEWAY_PORT": str(gw_port),
        "EVAL_MCP_PORT": str(mcp_port),
        "EVAL_MCP_HOST": "127.0.0.1",
        "EVAL_MCP_NAME": rt.get("mcp_name", "evaltools"),
        "EVAL_GATEWAY_LOG": str(svc / "gateway.jsonl"),
        "EVAL_CURRENT_FILE": str(svc / "current.json"),
        "EVAL_TOOLS_LOG": str(svc / "tools.jsonl"),
        "EVAL_ITEM_KEY_FILE": str(svc / "cur_item"),
        "EVAL_MAX_TOOL_CALLS": str(_max_tool_calls(lim)),
        "EVAL_TOOL_TIMEOUT": str(lim.get("tool_timeout_s", 150)),
        "EVAL_SEARCH_PROVIDER": search.get("provider", "serper"),
        "EVAL_SEARCH_ENDPOINT": search.get("endpoint", "https://google.serper.dev/search"),
        "EVAL_SEARCH_KEY": search.get("api_key", ""),
        "EVAL_SEARCH_TOP_K": str(search.get("top_k", 10)),
        "EVAL_SEARCH_COUNTRY": search.get("country", "en"),
        "EVAL_SEARCH_TIMEOUT": str(search.get("timeout_s", 20)),
        "EVAL_VISIT_BACKEND": str(visit.get("backend", "jina")),
        "EVAL_VISIT_FALLBACK_LOCAL": "1" if visit.get("fallback_local") else "0",
        "EVAL_JINA_ENDPOINT": str((visit.get("jina") or {}).get("endpoint", "https://r.jina.ai/")),
        "EVAL_JINA_KEY": str((visit.get("jina") or {}).get("api_key", "")),
        "EVAL_JINA_PROXY": str((visit.get("jina") or {}).get("proxy", "")),
        "EVAL_JINA_CONNECT_TIMEOUT": str((visit.get("jina") or {}).get("connect_timeout_s", 10)),
        "EVAL_JINA_READ_TIMEOUT": str((visit.get("jina") or {}).get("read_timeout_s", 60)),
        "EVAL_JINA_RETRIES": str((visit.get("jina") or {}).get("retries", 3)),
        "EVAL_FETCH_TIMEOUT": str(visit.get("fetch_timeout_s", 60)),
        "EVAL_FETCH_CONNECT_TIMEOUT": str(visit.get("fetch_connect_timeout_s", 10)),
        "EVAL_FETCH_TOTAL_S": str(visit.get("total_timeout_s", 180)),
        "EVAL_FETCH_ATTEMPTS": str(visit.get("attempts", 3)),
        "EVAL_FETCH_MAX_BYTES": str(visit.get("max_bytes", 3145728)),
        "EVAL_MAX_CONTENT_CHARS": str(visit.get("max_content_chars", 20000)),
        "EVAL_UA": visit.get("user_agent", ""),
        "EVAL_EXTRACTOR_BASE": ext.get("base_url", "") or "",
        "EVAL_EXTRACTOR_MODEL": ext.get("model", "") or "",
        "EVAL_EXTRACTOR_KEY": ext.get("api_key", "") or "",
        "EVAL_EXTRACTOR_MAX_TOKENS": str(ext.get("max_tokens", 3000)),
        "EVAL_EXTRACTOR_TIMEOUT": str(ext.get("timeout_s", 120)),
        "EVAL_EXTRACTOR_RETRIES": str(ext.get("retries", 2)),
    })
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def item_env(cfg, framework, item_key) -> dict:
    return service_env(cfg, {"EVAL_FRAMEWORK": framework, "EVAL_ITEM_KEY": item_key},
                       framework=framework)


def child_env(cfg, name) -> dict:
    """被测框架进程的环境：HOME 指向 evaluate/runtime 下的独立目录，代理照配置。"""
    env = _base_env(cfg)
    home = framework_home(cfg, name)
    home.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    parts = []
    node = node_bin_dir(cfg)
    if node:
        parts.append(str(node))
    local_bin = npm_prefix(cfg) / "bin"
    if local_bin.exists():
        parts.append(str(local_bin))
    parts.append(env["PATH"])
    env["PATH"] = os.pathsep.join(parts)
    return env


def masked(cfg) -> dict:
    """脱敏后的配置摘要，写进 run 目录留档。"""
    import copy

    snap = copy.deepcopy(cfg)
    snap.pop("_config_path", None)

    def scrub(d):
        for k, v in list(d.items()):
            if isinstance(v, dict):
                scrub(v)
            elif isinstance(v, str) and (k.endswith("api_key") or k == "api_key"):
                d[k] = "***" if v else ""
            elif isinstance(v, str) and k in ("proxy",):
                d[k] = v
        return d

    return scrub(snap)


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def port_open(host, port, timeout=0.4) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, int(port))) == 0


if __name__ == "__main__":  # 便于人工核对配置
    c = load(overrides=sys.argv[2:] if len(sys.argv) > 2 else ())
    print(json.dumps(masked(c), ensure_ascii=False, indent=2))
    problems = check(c)
    print("\n校验:", "通过" if not problems else problems)
