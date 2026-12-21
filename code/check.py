#!/usr/bin/env python
"""自检：验证配置、模型接入、search/visit 工具链、opencode 能否真正跑起来。

    python check.py                 # 全量自检（含 opencode 探针，约 1-3 分钟）
    python check.py --skip-frameworks   # 只做配置/网关/工具自检

五段：
  A 配置加载与校验
  B 生成 opencode 配置文件
  C 网关 + 模型接入（OpenAI 兼容协议发一句话）
  D MCP 工具自检（search 返回条数 + visit 抓到正文字符）
  E opencode 跑一条探针题，并核对 tools.jsonl 里确有 search 调用

退出码：0 全通过；1 配置/网关/模型/工具失败；2 框架探针失败。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import adapters  # noqa: E402
import common  # noqa: E402
import runner  # noqa: E402

FRAMEWORK = runner.FRAMEWORK
PROBE_QUESTION = ("You MUST call the search tool first to look up the query "
                  "'python programming language', then answer with how many "
                  "results it returned. Output only the number.")


def log(msg):
    print(f"[check] {msg}", flush=True)


def post_json(url, payload, headers=None, timeout=180):
    import requests
    return requests.post(url, json=payload, headers=headers or {},
                         timeout=timeout)


def section_c(cfg, report):
    gw = f"http://127.0.0.1:{common.framework_ports(cfg, FRAMEWORK)[0]}"
    model = cfg["model"]["name"]
    t0 = time.time()
    r = post_json(f"{gw}/v1/chat/completions", {
        "model": model, "max_tokens": 512, "temperature": 0, "stream": False,
        "messages": [{"role": "user", "content": "Reply with the single word: OK"}],
    }, {"Content-Type": "application/json"})
    reply = ""
    if r.status_code == 200:
        reply = (r.json().get("choices") or [{}])[0].get("message", {}).get("content", "")
    out = {"status": r.status_code, "reply": reply.strip()[:60],
           "latency_s": round(time.time() - t0, 2)}
    log(f"C 模型接入: openai={out['status']} {out['latency_s']}s reply={out['reply']!r}")
    report["model"] = out
    # 思考型模型可能把 token 全花在 reasoning 上导致 content 为空，
    # 此时只要 HTTP 200 就说明接入是通的（E 段还会验证真实生成）
    return bool(out["status"] == 200)


def section_d(cfg, report):
    env = common.service_env(cfg)
    env["EVAL_ITEM_KEY"] = "selftest"
    env["EVAL_FRAMEWORK"] = "selftest"
    cmd = [common.python_bin(cfg), str(HERE / "mcpserver.py"), "--selftest"]
    t0 = time.time()
    p = subprocess.run(cmd, env=env, cwd=str(common.eval_root(cfg)),
                       capture_output=True, text=True, timeout=600)
    text = (p.stdout or "") + (p.stderr or "")
    report["tools"] = {"exit": p.returncode, "latency_s": round(time.time() - t0, 1),
                       "tail": text.strip().splitlines()[-8:]}
    log(f"D 工具自检 exit={p.returncode} {report['tools']['latency_s']}s")
    for line in report["tools"]["tail"]:
        log(f"   {line}")
    return p.returncode == 0


def section_e(cfg, report):
    runner.ensure_services(cfg)
    tools_log = str(common.services_dir(cfg) / "tools.jsonl")
    key = f"probe:{FRAMEWORK}:{uuid.uuid4().hex[:6]}"
    runner.set_current(cfg, "setup_check", FRAMEWORK, key)
    ws = adapters.prepare_ws(cfg, f"probe_{FRAMEWORK}")
    since = time.time()
    item = {"id": f"probe_{FRAMEWORK}", "question": PROBE_QUESTION, "answer": "",
            "language": "en"}
    ctx = {"cfg": cfg, "ws": ws, "item": item, "item_key": key,
           "prompt": PROBE_QUESTION}
    t0 = time.time()
    try:
        out = adapters.RUNNERS[FRAMEWORK](ctx, item)
    except Exception as exc:  # noqa: BLE001
        out = {"status": "error", "error": f"{type(exc).__name__}: {exc}",
               "text": "", "usage": {}, "raw": "", "extra": {}}
    stats = adapters.count_tools(tools_log, key, since)
    entry = {"status": out.get("status"),
             "pred": (out.get("text") or "")[:80],
             "search": stats["search"], "visit": stats["visit"],
             "latency_s": round(time.time() - t0, 1),
             "error": (out.get("error") or "")[:200]}
    good = out.get("status") == "ok" and stats["search"] >= 1
    entry["passed"] = good
    report["framework"] = {FRAMEWORK: entry}
    log(f"E {FRAMEWORK}: status={entry['status']} search={entry['search']} "
        f"visit={entry['visit']} {entry['latency_s']}s "
        f"pred={entry['pred']!r} {'OK' if good else 'FAIL'} {entry['error'] or ''}")
    return good


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="")
    ap.add_argument("--set", action="append", default=[])
    ap.add_argument("--skip-frameworks", action="store_true")
    args = ap.parse_args(argv)

    report = {"ts": time.strftime("%F %T"), "sections": {}}
    t0 = time.time()

    # A 配置
    cfg = common.load(args.config or None, args.set)
    problems = common.check(cfg)
    report["config"] = {"problems": problems, "summary": common.masked(cfg)}
    if problems:
        log("A 配置校验失败: " + "; ".join(problems))
        _save(cfg, report, t0)
        return 1
    log(f"A 配置 OK: model={cfg['model']['name']} "
        f"frameworks={cfg['frameworks']['enabled']} "
        f"proxy={common.proxy_of(cfg) or '(无)'}")
    common.apply_proxy_env(cfg)

    # B 框架配置
    paths = adapters.prepare_all(cfg)
    missing = [k for k, v in paths.items() if v and not Path(v).exists()]
    report["framework_configs"] = paths
    if missing:
        log(f"B 框架配置生成失败: {missing}")
        _save(cfg, report, t0)
        return 1
    for k, v in paths.items():
        log(f"B 已生成: {k} -> {v}")

    # 服务
    runner.ensure_services(cfg)
    gw_p, mcp_p = common.framework_ports(cfg, FRAMEWORK)
    report["services"] = {FRAMEWORK: {"gateway": f"127.0.0.1:{gw_p}",
                                       "mcp": f"127.0.0.1:{mcp_p}"}}

    # C / D
    if not section_c(cfg, report):
        log("C 失败：模型接入不通")
        _save(cfg, report, t0)
        return 1
    if not section_d(cfg, report):
        log("D 失败：search/visit 工具链不通")
        _save(cfg, report, t0)
        return 1

    # E
    if args.skip_frameworks:
        log("E 跳过（--skip-frameworks）")
        _save(cfg, report, t0)
        return 0
    ok = section_e(cfg, report)
    _save(cfg, report, t0)
    log(f"自检{'通过' if ok else '未全通'}，用时 {int(time.time() - t0)}s")
    return 0 if ok else 2


def _save(cfg, report, t0):
    report["elapsed_s"] = int(time.time() - t0)
    d = common.output_dir(cfg) / "setup_check"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "report.json"
    p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"报告: {p}")


if __name__ == "__main__":
    sys.exit(main())
