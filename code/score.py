#!/usr/bin/env python
"""打分与报表：读 all.jsonl（兼容旧的 results.jsonl），算裁判/严格/近似正确率，
输出 Markdown 报表。

    python score.py --run-id r1              # 写 output/r1/report.md 并打印
    python score.py --run-id r1 --print-only
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import common  # noqa: E402

PUNCT = re.compile(r"[\s\u3000,.;:!?\"'`()\[\]{}<>/\\|~@#$%^&*_+=—-]+")


def normalize(text) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    s = re.sub(r"^[\-•*\d]+[.)]\s*", "", s)
    return PUNCT.sub(" ", s).strip()


def _core(text) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", normalize(text))


def is_correct(pred, gold) -> bool:
    p, g = normalize(pred), normalize(gold)
    if not p or p == "unknown":
        return False
    if p == g:
        return True
    pc, gc = _core(pred), _core(gold)
    if not pc or not gc:
        return False
    if len(pc) >= 4 and (pc in gc or gc in pc):
        return True
    return False


def near_correct(pred, gold) -> bool:
    p, g = normalize(pred), normalize(gold)
    if not p or not g:
        return False
    return difflib.SequenceMatcher(None, p, g).ratio() >= 0.85


def load_rows(path: Path):
    rows = []
    if not path.exists():
        return rows
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def judged(row):
    """裁判结论：True/False；没有裁判记录时返回 None。"""
    j = row.get("judge") or {}
    if j.get("ok") and j.get("correct") is not None:
        return bool(j["correct"])
    return None


def correct_of(row) -> bool:
    """优先用裁判结论，没有则回退字符串规则。"""
    v = judged(row)
    return v if v is not None else is_correct(row.get("pred"), row.get("answer"))


def _fmt(x):
    return f"{x:.1f}" if isinstance(x, float) else str(x)


def report(rows, run_id) -> str:
    by_fw = {}
    for r in rows:
        by_fw.setdefault(r.get("framework", "?"), []).append(r)
    lines = [f"# 评测报表 `{run_id}`", "",
             "口径：严格=归一化后完全一致或互相包含；近似=相似度 ≥0.85。"
             "`UNKNOWN` 计错。", ""]
    has_judge = any(judged(r) is not None for r in rows)
    head = ("| framework | n | ok | acc(裁判) | acc(严格) | acc(近似) | 平均耗时s | "
            "search/题 | visit/题 | 模型调用/题 | 输入tok | 输出tok | 缓存tok |")
    sep = "|" + "---|" * 13
    lines += [head, sep]
    total = {"n": 0, "ok": 0, "judge": 0, "strict": 0, "near": 0, "lat": 0.0,
             "s": 0, "v": 0, "calls": 0, "in": 0, "out": 0, "cached": 0}
    for fw in sorted(by_fw):
        rs = by_fw[fw]
        n = len(rs)
        ok = sum(1 for r in rs if r.get("status") == "ok")
        jc = sum(1 for r in rs if correct_of(r))
        strict = sum(1 for r in rs if is_correct(r.get("pred"), r.get("answer")))
        near = sum(1 for r in rs if is_correct(r.get("pred"), r.get("answer"))
                   or near_correct(r.get("pred"), r.get("answer")))
        lat = sum((r.get("latency_ms") or 0) / 1000 for r in rs) / max(n, 1)
        s = sum((r.get("tool_stats") or {}).get("search", 0) for r in rs) / max(n, 1)
        v = sum((r.get("tool_stats") or {}).get("visit", 0) for r in rs) / max(n, 1)
        calls = sum(r.get("model_calls") or 0 for r in rs) / max(n, 1)
        ti = sum((r.get("usage") or {}).get("input", 0) for r in rs)
        to = sum((r.get("usage") or {}).get("output", 0) for r in rs)
        tc = sum((r.get("usage") or {}).get("cached", 0) for r in rs)
        lines.append(
            f"| {fw} | {n} | {ok} | {jc / n:.1%} | {strict / n:.1%} | {near / n:.1%} | "
            f"{lat:.1f} | {s:.1f} | {v:.1f} | {calls:.1f} | {ti} | {to} | {tc} |")
        total["n"] += n
        total["ok"] += ok
        total["judge"] += jc
        total["strict"] += strict
        total["near"] += near
        total["lat"] += lat * n
        total["s"] += s * n
        total["v"] += v * n
        total["calls"] += calls * n
        total["in"] += ti
        total["out"] += to
        total["cached"] += tc
    n = total["n"] or 1
    lines.append(
        f"| **ALL** | {total['n']} | {total['ok']} | {total['judge'] / n:.1%} | "
        f"{total['strict'] / n:.1%} | {total['near'] / n:.1%} | {total['lat'] / n:.1f} | "
        f"{total['s'] / n:.1f} | {total['v'] / n:.1f} | {total['calls'] / n:.1f} | "
        f"{total['in']} | {total['out']} | {total['cached']} |")

    if has_judge:
        lines[2] = ("口径：裁判=deepseek 语义判定；严格=归一化后完全一致或互相包含；"
                    "近似=相似度 ≥0.85。`UNKNOWN` 计错。")
    wrong = [r for r in rows if not correct_of(r)]
    if wrong:
        lines += ["", "## 答错样例"]
        for r in wrong[:20]:
            why = (r.get("judge") or {}).get("reason") or ""
            lines.append(f"- {r.get('framework')}/{r.get('item_id')}: "
                         f"pred=`{(r.get('pred') or '')[:80]}` "
                         f"gold=`{(r.get('answer') or '')[:80]}`"
                         + (f"（{why[:60]}）" if why else ""))
    failed = [r for r in rows if r.get("status") != "ok"]
    if failed:
        lines += ["", "## 未成功条目"]
        for r in failed[:20]:
            lines.append(f"- {r.get('framework')}/{r.get('item_id')}: "
                         f"status={r.get('status')} error={(r.get('error') or '')[:120]}")
    return "\n".join(lines) + "\n"


def _fw_dirs(d: Path) -> list:
    """output/<run_id>/<framework>/ 子目录（含 all.jsonl 或 results.jsonl 的）。"""
    out = []
    if not d.is_dir():
        return out
    flat = (d / "all.jsonl").exists() or (d / "results.jsonl").exists()
    if flat and not any(x.is_dir() and ((x / "all.jsonl").exists()
                                        or (x / "results.jsonl").exists())
                        for x in d.iterdir()):
        return [d]          # 旧版平铺目录：直接当成一个框架目录
    for p in sorted(d.iterdir()):
        if p.is_dir() and ((p / "all.jsonl").exists() or (p / "results.jsonl").exists()):
            out.append(p)
    return out


def _load_dir(fd: Path) -> list:
    path = fd / "all.jsonl"
    if not path.exists():
        path = fd / "results.jsonl"
    rows = load_rows(path)
    last = {}
    for r in rows:
        last[(str(r.get("framework") or ""), str(r.get("item_id") or ""))] = r
    return list(last.values())


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--framework", default="all", help="all 或 opencode")
    ap.add_argument("--config", default="")
    ap.add_argument("--print-only", action="store_true")
    args = ap.parse_args(argv)
    cfg = common.load(args.config or None)
    d = common.output_dir(cfg) / args.run_id
    dirs = _fw_dirs(d)
    if args.framework != "all":
        wanted = {x for x in args.framework.split(",") if x}
        dirs = [p for p in dirs if p.name in wanted]
    if not dirs:
        raise SystemExit(f"没有结果: {d}/<framework>/all.jsonl（先跑 runner.py）")

    all_rows = []
    for fd in dirs:
        rows = _load_dir(fd)
        if not rows:
            print(f"[{fd.name}] 空，跳过")
            continue
        all_rows.extend(rows)
        label = args.run_id if fd == d else f"{args.run_id}/{fd.name}"
        text = report(rows, label)
        print(text)
        if not args.print_only:
            (fd / "report.md").write_text(text, encoding="utf-8")
            print(f"written: {fd / 'report.md'}")

    if not all_rows:
        return 0
    if len(dirs) > 1:
        summary = report(all_rows, f"{args.run_id}（跨框架汇总）")
        print(summary)
        if not args.print_only:
            (d / "summary.md").write_text(summary, encoding="utf-8")
            print(f"written: {d / 'summary.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
