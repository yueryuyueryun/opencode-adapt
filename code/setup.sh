#!/usr/bin/env bash
# 一键准备运行环境：全部装进 evaluate/runtime/，不碰系统目录，也不依赖本机已有路径。
#
#   ./setup.sh                 # 完整安装（便携 Python + Node + opencode）
#   ./setup.sh --python-only   # 只装 Python 及其依赖
#   ./setup.sh --node-only     # 只装 Node + opencode
#   ./setup.sh --force         # 已存在的组件也重新安装
#   ./setup.sh --locked        # Python 依赖按 requirements.lock.txt 的精确版本安装
#
# 所有外网请求（下载 Node、pip、npm）都走 code/config.json 里的 network.proxy。
set -euo pipefail

CODE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$CODE_DIR")"
CONFIG="${EVAL_CONFIG:-$CODE_DIR/config.json}"
PY_SEED="${PYTHON:-python3}"

DO_PY=1; DO_NODE=1; FORCE=0; LOCK=0
for arg in "$@"; do
  case "$arg" in
    --python-only) DO_NODE=0 ;;
    --node-only) DO_PY=0 ;;
    --force) FORCE=1 ;;
    --locked) LOCK=1 ;;
    *) echo "未知参数: $arg" >&2; exit 2 ;;
  esac
done

# 从配置里读参数（相对路径一律相对 evaluate/ 根目录）
eval "$("$PY_SEED" - "$CONFIG" "$ROOT" <<'PY'
import sys, shlex, json
from pathlib import Path
root = Path(sys.argv[2]).resolve()
cfg_path = sys.argv[1]
import importlib.util
spec = importlib.util.spec_from_file_location("common", root / "code" / "common.py")
common = importlib.util.module_from_spec(spec); spec.loader.exec_module(common)
cfg = common.load(cfg_path)
def p(key):
    v = cfg["runtime"].get(key) or ""
    return str((root / v).resolve()) if v else ""
py_rel = str(cfg["runtime"].get("python") or "runtime/python/bin/python3")
vals = {
    "PROXY": common.proxy_of(cfg) or "",
    "NO_PROXY": common.no_proxy_of(cfg) or "",
    "PY_DIR": str((root / py_rel).resolve().parent.parent),
    "PY_URLS": " ".join(cfg["runtime"].get("python_urls") or ([cfg["runtime"]["python_url"]] if cfg["runtime"].get("python_url") else [])),
    "NODE_URLS": " ".join(cfg["runtime"].get("node_urls") or []),
    "PIP_INDEX": str(cfg["runtime"].get("pip_index") or ""),
    "NPM_REGISTRY": str(cfg["runtime"].get("npm_registry") or ""),
    "PY_VERSION": str(cfg["runtime"].get("python_version") or ""),
    "NODE_VERSION": str(cfg["runtime"].get("node_version") or ""),
    "NODE_DIR": p("node_dir"),
    "NPM_PREFIX": p("npm_prefix"),
}
vals["PKG_OPENCODE"] = str(cfg["frameworks"].get("opencode", {}).get("package") or "")
for k, v in vals.items():
    print(f"{k}={shlex.quote(v)}")
PY
)"

say() { printf '\n=== %s ===\n' "$*"; }

# 从若干候选地址下载，成功后用 check_cmd 校验完整性（gzip -t / tar -tJf）
fetch_first() {           # fetch_first <保存路径> <校验命令...> -- <url1> <url2> ...
  local out="$1"; shift
  local check=()
  while [ "$1" != "--" ]; do check+=("$1"); shift; done
  shift
  local url
  for url in "$@"; do
    [ -n "$url" ] || continue
    echo "下载 $url"
    if curl -fL "${curl_proxy[@]}" --retry 3 --retry-delay 2 --connect-timeout 20 \
         --max-time 1800 -o "$out" "$url"; then
      if "${check[@]}" "$out" 2>/dev/null; then
        return 0
      fi
      echo "校验失败，换下一个地址" >&2
    else
      echo "下载失败，换下一个地址" >&2
    fi
  done
  rm -f "$out"
  return 1
}

export http_proxy="${PROXY}"; export https_proxy="${PROXY}"
export HTTP_PROXY="${PROXY}"; export HTTPS_PROXY="${PROXY}"
export NO_PROXY="${NO_PROXY}"; export no_proxy="${NO_PROXY}"

curl_proxy=()
[ -n "${PROXY}" ] && curl_proxy=(-x "${PROXY}")

# --------------------------------------------------------------------------- #
# Python
# --------------------------------------------------------------------------- #
if [ "$DO_PY" = 1 ]; then
  say "Python ${PY_VERSION} -> ${PY_DIR}"
  # 便携版 CPython（python-build-standalone）：解压即用，不依赖本机任何解释器，
  # 整个 runtime/ 目录可以随 evaluate/ 一起搬走。
  if [ ! -x "${PY_DIR}/bin/python3" ] || [ "$FORCE" = 1 ]; then
    if [ -z "${PY_URLS}" ]; then
      echo "config.json 的 runtime.python_urls 为空；请填入 python-build-standalone 的下载地址，"
      echo "或手动把任意 Python>=3.10 放到 ${PY_DIR} 并把 runtime.python 指到它的 bin/python3" >&2
      exit 1
    fi
    mkdir -p "$(dirname "${PY_DIR}")"
    tarball="${ROOT}/runtime/_python.tar.gz"
    # shellcheck disable=SC2086
    fetch_first "$tarball" gzip -t -- ${PY_URLS} || {
      echo "所有 Python 下载地址都失败；可手动放到 ${PY_DIR}" >&2; exit 1; }
    rm -rf "${PY_DIR}"
    mkdir -p "${PY_DIR}"
    tar -xzf "$tarball" -C "${PY_DIR}" --strip-components=1
    rm -f "$tarball"
  fi
  PY="${PY_DIR}/bin/python3"
  "$PY" -c 'import sys; assert sys.version_info >= (3,10), sys.version' || {
    echo "需要 Python >= 3.10（mcp 的硬要求）" >&2; exit 1; }
  echo "python ${PY_VERSION} ($("$PY" -V))"

  say "Python 依赖"
  PIP_ARGS=()
  [ -n "${PROXY}" ] && PIP_ARGS+=(--proxy "${PROXY}")
  [ -n "${PIP_INDEX}" ] && PIP_ARGS+=(--index-url "${PIP_INDEX}")
  REQ="${CODE_DIR}/requirements.txt"
  if [ "$LOCK" = 1 ]; then
    REQ="${CODE_DIR}/requirements.lock.txt"
    [ -f "$REQ" ] || { echo "缺少 ${REQ}（--locked 需要该文件）" >&2; exit 1; }
    echo "使用锁定版本: $(basename "$REQ")（$(grep -c '==' "$REQ") 个包）"
  fi
  "$PY" -m pip install -q --upgrade pip "${PIP_ARGS[@]}"
  "$PY" -m pip install -q -r "$REQ" "${PIP_ARGS[@]}"
  echo "已安装: $("$PY" -c 'import mcp,requests,trafilatura,bs4,readability;print("mcp ok")')"
fi

# --------------------------------------------------------------------------- #
# Node + opencode
# --------------------------------------------------------------------------- #
if [ "$DO_NODE" = 1 ]; then
  say "Node.js ${NODE_VERSION} -> ${NODE_DIR}"
  if [ -z "${NODE_VERSION}" ]; then
    echo "config.json 里 runtime.node_version 为空" >&2; exit 1
  fi
  want="$("$NODE_DIR/bin/node" -v 2>/dev/null || true)"
  if [ "$want" != "v${NODE_VERSION}" ] || [ "$FORCE" = 1 ]; then
    mkdir -p "$(dirname "$NODE_DIR")"
    tarball="$ROOT/runtime/node-v${NODE_VERSION}-linux-x64.tar.xz"
    urls=()
    for u in ${NODE_URLS}; do urls+=("${u//\{version\}/${NODE_VERSION}}"); done
    # shellcheck disable=SC2086
    fetch_first "$tarball" tar -tJf -- "${urls[@]}" || {
      echo "所有 Node 下载地址都失败" >&2; exit 1; }
    rm -rf "$NODE_DIR" "$ROOT/runtime/node-v${NODE_VERSION}-linux-x64"
    tar -xJf "$tarball" -C "$ROOT/runtime"
    mv "$ROOT/runtime/node-v${NODE_VERSION}-linux-x64" "$NODE_DIR"
    rm -f "$tarball"
  fi
  echo "node $("$NODE_DIR/bin/node" -v) / npm $("$NODE_DIR/bin/npm" -v)"

  say "opencode -> ${NPM_PREFIX}"
  mkdir -p "$NPM_PREFIX"
  export PATH="${NODE_DIR}/bin:${PATH}"
  export npm_config_proxy="${PROXY}" npm_config_https_proxy="${PROXY}"
  [ -n "${NPM_REGISTRY}" ] && export npm_config_registry="${NPM_REGISTRY}"
  export npm_config_no_proxy="${NO_PROXY}"
  export npm_config_fund=false npm_config_audit=false npm_config_progress=false
  pkgs=()
  [ -n "${PKG_OPENCODE}" ] && pkgs+=("${PKG_OPENCODE}")
  if [ "$FORCE" = 1 ]; then
    "${NODE_DIR}/bin/npm" install -g --prefix "$NPM_PREFIX" "${pkgs[@]}"
  else
    # 已装则跳过（npm 会自己判断版本）
    "${NODE_DIR}/bin/npm" install -g --prefix "$NPM_PREFIX" "${pkgs[@]}"
  fi
  for b in opencode; do
    if [ -x "${NPM_PREFIX}/bin/${b}" ]; then
      echo "ok ${b}: $("${NPM_PREFIX}/bin/${b}" --version 2>/dev/null | head -1)"
    else
      echo "缺少 ${b}（检查 config.json frameworks 里的 package 与 bin 名）" >&2
    fi
  done
fi

say "完成"
echo "下一步："
echo "  ${PY:-<runtime>/bin/python3} ${CODE_DIR}/check.py                        # 自检（配置/模型/工具/opencode）"
echo "  ${PY:-<runtime>/bin/python3} ${CODE_DIR}/runner.py --run-id r1 --limit 2  # 试跑两条"
