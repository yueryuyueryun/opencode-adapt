#!/usr/bin/env python
"""评测主循环（opencode 单框架版）：逐条执行、逐条追加写盘、支持断点续跑。

用法：
    python runner.py --run-id r1                 # 全数据集
    python runner.py --run-id r1 --limit 10      # 只跑前 10 条
    python runner.py --run-id r1 --dry-run       # 只看计划不执行

输出文件：output/<run_id>/opencode/
    all.jsonl            所有成功执行的问答对（权威记录，断点续跑扫它）
    correct.jsonl        裁判判定为正确的子集
    error.jsonl          裁判判定为错误的子集
    traces/<item>.jsonl  每条条目的框架原始事件流（只读旁路）
  output/<run_id>/opencode/config_snapshot.json 本次运行的脱敏配置
  output/<run_id>/opencode/report.md             score.py 生成的报表
断点续跑规则：all.jsonl 里 (framework, item_id) 最后一条为 ok 且
prompt_version/model 与本次一致 → 跳过；否则重跑。写入单写者 + fsync，
崩溃留下的半行在下次启动时截断；失败/超时条目不留文件、不落盘。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import adapters  # noqa: E402
import common  # noqa: E402
import judge  # noqa: E402
import prompts  # noqa: E402

FRAMEWORK = "opencode"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# 运行目录 / 锁 / 续跑
# --------------------------------------------------------------------------- #
def run_dir(cfg, run_id) -> Path:
    d = common.output_dir(cfg) / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def fw_dir(cfg, run_id, create=True) -> Path:
    """结果目录：output/<run_id>/opencode/"""
    d = run_dir(cfg, run_id) / FRAMEWORK
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


def acquire_lock(d: Path):
    fh = open(d / ".lock", "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"另一个 runner 正在使用 {d}")
    fh.seek(0)
    fh.truncate()
    fh.write(f"pid={os.getpid()} started={time.strftime('%F %T')}\n")
    fh.flush()
    return fh


def load_done(results: Path) -> dict:
    done = {}
    if not results.exists():
        return done
    raw = results.read_bytes()
    if raw and not raw.endswith(b"\n"):
        cut = raw.rfind(b"\n") + 1
        results.write_bytes(raw[:cut])
        log(f"[resume] 截断崩溃残留半行，保留 {cut} 字节")
        raw = raw[:cut]
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        done[(row.get("framework"), row.get("item_id"))] = row
    return done


class Writer:
    """单写者：追加一行 → flush → fsync，进程崩溃最多丢当前这条。"""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a", encoding="utf-8")

    def write(self, row):
        self.fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.fh.flush()
        os.fsync(self.fh.fileno())

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


def drop_item_rows(all_path: Path, item_id: str) -> int:
    """删除 all.jsonl 中该 item 的所有行（原子替换），返回删除行数。"""
    rows = judge.read_jsonl(all_path)
    keep = [r for r in rows if str(r.get("item_id")) != str(item_id)]
    if len(keep) == len(rows):
        return 0
    tmp = all_path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in keep:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, all_path)
    return len(rows) - len(keep)


def purge_unfinished(all_path: Path) -> int:
    """删除 all.jsonl 里 status != ok 的历史行（旧策略遗留），保证文件里只有成功记录。"""
    rows = judge.read_jsonl(all_path)
    keep = [r for r in rows if r.get("status") == "ok"]
    if len(keep) == len(rows):
        return 0
    tmp = all_path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in keep:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, all_path)
    return len(rows) - len(keep)


def rebuild_splits(d: Path, all_path: Path):
    """由 all.jsonl 重建 correct.jsonl / error.jsonl（幂等，修复崩溃残留）。"""
    rows = judge.read_jsonl(all_path)
    if not rows:
        for name in ("correct.jsonl", "error.jsonl"):
            p = d / name
            if not p.exists():
                p.write_text("", encoding="utf-8")
        return 0, 0
    return judge.write_splits(d, rows)


# --------------------------------------------------------------------------- #
# 常驻服务：本地网关 + MCP(http)
# --------------------------------------------------------------------------- #
def _spawn(cmd, env, cwd, logfile, pidfile=None):
    logfile.parent.mkdir(parents=True, exist_ok=True)
    fh = open(logfile, "ab")
    proc = subprocess.Popen(cmd, env=env, cwd=str(cwd), stdin=subprocess.DEVNULL,
                            stdout=fh, stderr=subprocess.STDOUT,
                            start_new_session=True)
    if pidfile is not None:
        pidfile.write_text(str(proc.pid), encoding="utf-8")
    return proc


def _our_service(pidfile, script_name) -> bool:
    """pidfile 里的进程还活着，且跑的是本目录下的那个脚本（防止复用到别的副本）。"""
    try:
        pid = int(pidfile.read_text().strip())
    except Exception:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except Exception:
        return True
    return script_name in cmdline and str(HERE) in cmdline


def _kill_pidfile(pidfile):
    try:
        pid = int(pidfile.read_text().strip())
        os.kill(pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        pidfile.unlink()
    except Exception:
        pass


def _listener_pids(port):
    """找出监听 127.0.0.1:<port> 的进程号（不依赖 ss/lsof）。"""
    import glob
    target = "%04X" % port
    inodes = set()
    for line in open("/proc/net/tcp").read().splitlines()[1:]:
        f = line.split()
        if len(f) > 9 and f[3] == "0A" and f[1].split(":")[1] == target:
            inodes.add(f[9])
    if not inodes:
        return []
    pids = []
    for d in glob.glob("/proc/[0-9]*"):
        try:
            for fd in os.listdir(d + "/fd"):
                try:
                    link = os.readlink(f"{d}/fd/{fd}")
                except OSError:
                    continue
                if link.startswith("socket:[") and link[8:-1] in inodes:
                    pids.append(int(d.rsplit("/", 1)[1]))
                    break
        except OSError:
            continue
    return pids


def _free_port_if_ours(port, name):
    """端口被本项目的旧进程占着（例如换了目录副本）就清掉，别人占着就报错。"""
    for pid in _listener_pids(port):
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
        except Exception:
            continue
        if str(HERE / name) in cmd or str(HERE / (name + ".py")) in cmd:
            log(f"清理占用 {port} 的旧进程 pid={pid}")
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    for _ in range(50):
        if not common.port_open("127.0.0.1", port):
            return
        time.sleep(0.1)
    raise SystemExit(f"端口 {port} 被其它程序占用，请先处理：{_listener_pids(port)}")


def _wait_port(port, seconds, name):
    t0 = time.time()
    while time.time() - t0 < seconds:
        if common.port_open("127.0.0.1", port):
            return True
        time.sleep(0.3)
    raise SystemExit(f"{name} 未在 {seconds}s 内监听 127.0.0.1:{port}")


def ensure_services(cfg):
    """起本地网关（:8818）与 MCP(http)（:8820），opencode 通过 MCP 调 search/visit。"""
    svc = common.services_dir(cfg)
    svc.mkdir(parents=True, exist_ok=True)
    env = common.service_env(cfg)
    py = common.python_bin(cfg)
    gw_port, mcp_port = common.framework_ports(cfg, FRAMEWORK)
    services = [("gateway", "gateway.py", [], gw_port, 20),
                ("mcp_http", "mcpserver.py", ["--http"], mcp_port, 40)]
    for name, script, extra, port, wait in services:
        pidfile = svc / f"{name}.pid"
        if _our_service(pidfile, script):
            log(f"{name} 已在运行（pid={pidfile.read_text().strip()}）")
            continue
        _kill_pidfile(pidfile)
        if common.port_open("127.0.0.1", port):
            _free_port_if_ours(port, script)
        proc = _spawn([py, str(HERE / script), *extra], env, common.eval_root(cfg),
                      svc / f"{name}.log", pidfile)
        _wait_port(port, wait, name)
        if proc.poll() is not None:
            tail = (svc / f"{name}.log").read_text(errors="replace").strip().splitlines()[-5:]
            raise SystemExit(f"{name} 启动失败（退出码 {proc.returncode}）：" + " | ".join(tail))
        log(f"{name} 已启动 :{port}")


def set_current(cfg, run_id, framework, item_key):
    svc = common.services_dir(cfg)
    svc.mkdir(parents=True, exist_ok=True)
    payload = {"run_id": run_id, "framework": framework, "item_key": item_key,
               "ts": time.time()}
    for name in ("current.json", "cur_item"):
        p = svc / name
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload) if name.endswith(".json") else item_key)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def load_items(cfg, dataset, limit, offset, only):
    path = Path(dataset)
    if not path.is_absolute():
        path = common.input_dir(cfg) / path if not (common.eval_root(cfg) / path).exists() else common.eval_root(cfg) / path
    if not path.exists():
        raise SystemExit(f"数据集不存在: {path}")
    items = []
    with open(path, "r", encoding="utf-8") as fh:
        for i, line in enumerate(fh):
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            row.setdefault("id", f"{Path(path).stem}_{i}")
            items.append(row)
    if only:
        wanted = set(only.split(","))
        items = [x for x in items if str(x.get("id")) in wanted]
    if offset:
        items = items[offset:]
    if limit:
        items = items[:limit]
    return items


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--dataset", default="example.jsonl")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--only", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config", default="")
    ap.add_argument("--set", action="append", default=[])
    args = ap.parse_args(argv)

    cfg = common.load(args.config or None, args.set)
    problems = common.check(cfg)
    if problems:
        raise SystemExit("配置有问题:\n  " + "\n  ".join(problems))
    common.apply_proxy_env(cfg)

    items = load_items(cfg, args.dataset, args.limit, args.offset, args.only)
    model = cfg["model"]["name"]

    d = run_dir(cfg, args.run_id)
    fd = fw_dir(cfg, args.run_id, create=not args.dry_run)
    lock = acquire_lock(fd) if fd.exists() else None
    all_path = fd / "all.jsonl"
    done = load_done(all_path) if all_path.exists() else {}
    if not args.dry_run:
        n_purged = purge_unfinished(all_path)
        if n_purged:
            log(f"[resume] 清理 {n_purged} 条历史未成功记录（失败不落盘）")
            done = load_done(all_path) if all_path.exists() else {}
        n_ok, n_bad = rebuild_splits(fd, all_path)
        if done:
            log(f"[{FRAMEWORK}] 已有 {len(done)} 条记录；"
                f"correct={n_ok} error={n_bad}（由 all.jsonl 重建）")
        (fd / "config_snapshot.json").write_text(
            json.dumps(common.masked(cfg), ensure_ascii=False, indent=2),
            encoding="utf-8")
        fw_cfg = adapters.prepare_all(cfg)
        log(f"[config] {FRAMEWORK}: {fw_cfg.get(FRAMEWORK)}")

    plan = []
    for it in items:
        key = f"{FRAMEWORK}:{it['id']}"
        prev = done.get((FRAMEWORK, it["id"]))
        same_envelope = (prev is not None
                         and prev.get("prompt_version") == prompts.PROMPT_VERSION
                         and prev.get("model") == model)
        if prev is not None and prev.get("status") == "ok" and same_envelope:
            continue          # 已完成：永不重跑
        plan.append((it, key, prev))

    if args.dry_run:
        if not plan:
            log("没有需要执行的条目（全部已完成）")
        for it, key, prev in plan:
            log(f"[dry] {key} " + (f"（上次 {prev.get('status')}）" if prev else "（新）"))
        if lock:
            lock.close()
        return 0
    if not plan:
        log("没有需要执行的条目（全部已完成）")
        if lock:
            lock.close()
        return 0

    ensure_services(cfg)
    seq = max([int(r.get("seq") or 0) for r in done.values()] + [0])
    writers = {"all": Writer(fd / "all.jsonl"),
               "ok": Writer(fd / "correct.jsonl"),
               "bad": Writer(fd / "error.jsonl")}
    t_start = time.time()
    n_saved, n_skipped = 0, 0

    def _reopen():
        for w in writers.values():
            w.close()
        writers["all"] = Writer(fd / "all.jsonl")
        writers["ok"] = Writer(fd / "correct.jsonl")
        writers["bad"] = Writer(fd / "error.jsonl")

    log(f"run_id={args.run_id} framework={FRAMEWORK} items={len(items)} "
        f"dataset={cfg['paths']['input_dir']}/{args.dataset} model={model} "
        f"prompt={prompts.PROMPT_VERSION} 待执行={len(plan)}")
    for i, (item, key, prev) in enumerate(plan, 1):
        item_id = item["id"]
        log(f"[{i}/{len(plan)}] run {key}")
        ws = adapters.prepare_ws(cfg, f"{FRAMEWORK}_{item_id}")
        set_current(cfg, args.run_id, FRAMEWORK, key)
        since = time.time()
        ctx = {"cfg": cfg, "ws": ws, "item": item, "item_key": key,
               "prompt": prompts.build_prompt(
                   item.get("question", ""), item.get("language"),
                   cfg["limits"]["max_tool_calls"])}
        t_run = time.time()
        try:
            out = adapters.RUNNERS[FRAMEWORK](ctx, item)
        except Exception as exc:  # noqa: BLE001
            out = {"status": "error", "text": "", "raw": "",
                   "usage": {"input": 0, "output": 0, "cached": 0},
                   "error": f"{type(exc).__name__}: {exc}"[:500], "extra": {}}
        run_ms = int((time.time() - t_run) * 1000)
        # prediction：直接使用框架原始最终输出，不做任何抽取/挑行
        text = str(out.get("text") or "")
        pred = text.strip()
        out.setdefault("extra", {})
        tools_log = str(common.services_dir(cfg) / "tools.jsonl")
        gw_log = str(common.services_dir(cfg) / "gateway.jsonl")
        stats = adapters.count_tools(tools_log, key, since)
        gw = adapters.count_gateway(gw_log, key, since)
        usage = out.get("usage") or {}
        if not any(usage.values()):
            usage = {"input": gw["input"], "output": gw["output"], "cached": gw["cached"]}
        # 只读旁路：把框架原始事件流写进 traces/<item_id>.jsonl（失败/超时也写）
        trace_rel, trace_events = None, 0
        tcfg = cfg.get("trace") or {}
        lines = [str(x).rstrip("\n") for x in (out.get("trace_lines") or []) if str(x).strip()]
        tpath = None
        if tcfg.get("enabled", True) and lines:
            max_lines = int(tcfg.get("max_lines") or 20000)
            if len(lines) > max_lines:
                lines = lines[:max_lines] + [json.dumps(
                    {"type": "eval_trace_truncated", "dropped": len(lines) - max_lines},
                    ensure_ascii=False)]
            tdir = fd / "traces"
            tdir.mkdir(parents=True, exist_ok=True)
            safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(item_id))
            tpath = tdir / (safe_id + ".jsonl")
            meta = {"type": "eval_trace_meta", "run_id": args.run_id,
                    "framework": FRAMEWORK, "item_id": item_id, "model": model,
                    "prompt_version": prompts.PROMPT_VERSION, "ts": time.time()}
            try:
                with open(tpath, "w", encoding="utf-8") as tf:
                    tf.write(json.dumps(meta, ensure_ascii=False) + "\n")
                    for ln in lines:
                        tf.write(ln + "\n")
                    tf.flush()
                    os.fsync(tf.fileno())
                trace_rel = f"{FRAMEWORK}/traces/{tpath.name}"
                trace_events = len(lines)
            except OSError as e:
                log(f"[trace] 写入失败：{e}")
        gold = item.get("answer", "")
        row = {
            "run_id": args.run_id,
            "seq": 0,
            "framework": FRAMEWORK,
            "item_id": item_id,
            "origin_id": item.get("origin_id"),
            "variant": item.get("variant"),
            "tier": item.get("tier"),
            "dataset": item.get("dataset"),
            "language": item.get("language"),
            "question": item.get("question", ""),
            "answer": gold,
            "pred": pred,
            "status": out.get("status"),
            "error": out.get("error"),
            "latency_ms": int(out.get("latency_ms") or run_ms),
            "usage": {"input": int(usage.get("input") or 0),
                      "output": int(usage.get("output") or 0),
                      "cached": int(usage.get("cached") or 0)},
            "model_calls": gw["calls"],
            "tool_stats": stats,
            "model": model,
            "prompt_version": prompts.PROMPT_VERSION,
            "extra": out.get("extra") or {},
            "raw": (out.get("raw") or "")[:12000],
            "trace": trace_rel,
            "trace_events": trace_events,
            "ts": time.time(),
        }
        jd = judge.judge_answer(cfg, row["question"], gold, pred, row["language"])
        if not jd["ok"]:
            log(f"  [judge] {jd.get('attempts') or 0} 次尝试均失败"
                f"（{str(jd.get('error'))[:80]}），回退字符串规则")
        row["judge"] = {
            "ok": jd["ok"], "correct": jd["correct"],
            "by": "judge" if jd["ok"] else "heuristic",
            "model": jd["model"], "reason": jd["reason"],
            "latency_ms": jd["latency_ms"], "usage": jd["usage"],
            "error": jd["error"], "attempts": jd.get("attempts"),
        }
        correct = judge.is_correct(row)
        row["verdict"] = {"correct": bool(correct), "by": row["judge"]["by"]}
        # ---- 落盘策略：只有完整成功的一条才写入；失败/超时/未跑完一律不写 ----
        if row["status"] != "ok":
            n_skipped += 1
            if trace_rel and tpath is not None:   # 未成功：连带轨迹文件一起丢弃
                try:
                    tpath.unlink()
                except OSError:
                    pass
                row["trace"], row["trace_events"] = None, 0
            log(f"[{i}/{len(plan)}] skip status={row['status']} "
                f"{str(row.get('error') or '')[:80]!r} —— 不落盘，下次重跑自动重试")
            continue
        if (FRAMEWORK, item_id) in done:
            # 同一条已有旧记录（prompt_version/model 变更后重跑）：先删旧，保证不重复
            for w in writers.values():
                w.close()
            dropped = drop_item_rows(fd / "all.jsonl", item_id)
            rebuild_splits(fd, fd / "all.jsonl")
            _reopen()
            log(f"  [dedup] 该条旧记录 {dropped} 行已替换，保持单条")
        seq += 1
        row["seq"] = seq
        row["ts"] = time.time()
        writers["all"].write(row)
        (writers["ok"] if correct else writers["bad"]).write(row)
        done[(FRAMEWORK, item_id)] = row
        n_saved += 1
        # 每条结束即时打一行摘要，便于 tail 日志观察进度
        log(f"[{i}/{len(plan)}] {row['status']} lat={row['latency_ms']}ms "
            f"tools=s{stats['search']}/v{stats['visit']} calls={gw['calls']} "
            f"judge={'✓' if correct else '✗'} pred={pred[:60]!r}")
    for w in writers.values():
        w.close()
    n_ok, n_bad = rebuild_splits(fd, fd / "all.jsonl")
    if lock:
        lock.close()
    log(f"完成：成功写入 {n_saved} 条，跳过 {n_skipped} 条，"
        f"用时 {int(time.time() - t_start)}s；"
        f"{FRAMEWORK}(correct={n_ok}, error={n_bad})；输出目录 {fd}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
