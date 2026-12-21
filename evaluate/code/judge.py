#!/usr/bin/env python
"""裁判层：用裁判 LLM 判断 pred 是否回答了 gold（语义等价即算对）。

设计（对应需求）：
  * 裁判模型固定用 deepseek（config.judge，独立于被测模型，移植后也不变）；
  * 输入 (题目, 标准答案, 模型答案)，输出严格 JSON {"correct": bool, "reason": "..."}；
  * 只判"能不能回答标准答案"，不要求字面一致（大小写/中英文/缩写/同义都算对）；
  * 最多尝试 attempts 次（默认 3，含首次）；三次都失败（超时/401/解析不出）
    才回退到 score.is_correct 的字符串规则，并记 judge.by="heuristic"；
  * 每次判定同样不经过本地网关，成本记在 row["judge"] 里。

作为脚本使用（对已有 run 补判 / 重判）：
    python judge.py --run-id r1                # 只判还没有 judge 的记录
    python judge.py --run-id r1 --rejudge      # 全部重判
    python judge.py --run-id r1 --limit 5      # 只判前 5 条缺判定的
 判完会重写 all.jsonl，并重新生成 correct.jsonl / error.jsonl。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import common  # noqa: E402

JUDGE_PROMPT = """You are a strict grader for a question-answering benchmark.

Question:
{question}

Reference answer (gold):
{gold}

Model answer:
{pred}

Decide whether the model answer answers the question and matches the reference
answer in meaning. Rules:
- Semantic equivalence is enough: ignore case, punctuation, articles, word
  order, abbreviations, Chinese/English wording and extra whitespace.
- Numbers, dates, names and codes count as correct when they refer to the same
  value or entity (e.g. "Saturn" == "Saturna" is NOT the same; "1,234" == "1234" is).
- If the model answer contains the reference answer plus extra unrelated text
  but no contradicting claim, it is still correct.
- The model answer "UNKNOWN", an empty string, or an unrelated answer is wrong.
- A partially correct answer that omits the key element is wrong.

Reply with JSON only, no markdown:
{{"correct": true or false, "reason": "one short sentence"}}
"""

MAX_PRED_CHARS = 2000
MAX_GOLD_CHARS = 2000


def settings(cfg) -> dict:
    """judge 段 → 回落 model（裁判固定用 judge 配置，未填则跟随被测模型）。"""
    jd = cfg.get("judge") or {}
    model = cfg.get("model") or {}
    base = (jd.get("base_url") or model.get("base_url") or "").rstrip("/")
    return {
        "enabled": bool(jd.get("enabled", True)),
        "base": base,
        "model": jd.get("model") or model.get("name") or "",
        "api_key": (jd.get("api_key") or model.get("api_key") or ""),
        "max_output_tokens": int(jd.get("max_output_tokens") or 300),
        "timeout_s": float(jd.get("timeout_s") or 60),
        "attempts": int(jd.get("attempts") or (int(jd.get("retries") or 2) + 1)),
        "temperature": float(jd.get("temperature", 0.0)),
        # 出网代理：judge.proxy 优先，留空则跟随 network.proxy；本机地址一律不走代理
        "proxy": str(jd.get("proxy") or (cfg.get("network") or {}).get("proxy") or ""),
    }


def _url(base: str) -> str:
    base = base.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _proxies(base: str, proxy: str = ""):
    """裁判出网代理：配置优先（judge.proxy → network.proxy），本机地址不走代理。"""
    host = re.sub(r"^https?://", "", base).split("/")[0].split(":")[0].lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return {"http": None, "https": None}
    p = proxy or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    return {"http": p or None, "https": p or None}


_JSON_RE = re.compile(r"\{.*\}", re.S)
_FENCE_RE = re.compile(r"^\s*```[a-zA-Z]*\s*|\s*```\s*$")


def _strip_fence(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = _FENCE_RE.sub("", t).strip()
    return t


def parse_verdict(text: str):
    """从裁判输出里解析 (correct, reason)。解析不出返回 (None, raw)。"""
    t = _strip_fence(text)
    m = _JSON_RE.search(t)
    if m:
        try:
            obj = json.loads(m.group(0))
            val = obj.get("correct")
            if isinstance(val, str):
                val = val.strip().lower() in ("true", "yes", "correct", "1")
            if isinstance(val, bool):
                return val, str(obj.get("reason") or "")[:300]
        except Exception:
            pass
    low = t.lower()
    if low.startswith("true") or low == "true":
        return True, t[:300]
    if low.startswith("false") or low == "false":
        return False, t[:300]
    return None, t[:300]


def judge_answer(cfg, question, gold, pred, language=None) -> dict:
    """返回 {ok, correct, reason, model, latency_ms, usage, error}。"""
    st = settings(cfg)
    out = {"ok": False, "correct": None, "reason": "", "model": st["model"],
           "latency_ms": 0, "usage": {"input": 0, "output": 0}, "error": "",
           "attempts": 0}
    if not st["enabled"]:
        out["error"] = "judge disabled"
        return out
    pred = (pred or "").strip()
    gold = (gold or "").strip()
    if not pred:
        out.update(ok=True, correct=False, reason="empty prediction")
        return out
    if pred.upper() == "UNKNOWN":
        out.update(ok=True, correct=False, reason="model answered UNKNOWN")
        return out
    if not gold:
        out["error"] = "empty gold answer"
        return out
    if not st["base"] or not st["model"]:
        out["error"] = "judge base_url/model 未配置"
        return out

    prompt = JUDGE_PROMPT.format(question=(question or "")[:MAX_PRED_CHARS],
                                 gold=gold[:MAX_GOLD_CHARS],
                                 pred=pred[:MAX_PRED_CHARS])
    payload = {
        "model": st["model"],
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": st["max_output_tokens"],
        "temperature": st["temperature"],
    }
    headers = {"Content-Type": "application/json"}
    if st["api_key"]:
        headers["Authorization"] = f"Bearer {st['api_key']}"
    t0 = time.time()
    last_err = ""
    for attempt in range(1, st["attempts"] + 1):
        out["attempts"] = attempt
        try:
            r = requests.post(_url(st["base"]), json=payload, headers=headers,
                              timeout=st["timeout_s"],
                              proxies=_proxies(st["base"], st.get("proxy", "")))
            if r.status_code != 200:
                last_err = f"HTTP {r.status_code}: {r.text[:200]}"
            else:
                data = r.json()
                content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                correct, reason = parse_verdict(content)
                u = data.get("usage") or {}
                out["latency_ms"] = int((time.time() - t0) * 1000)
                out["usage"] = {"input": int(u.get("prompt_tokens") or 0),
                                "output": int(u.get("completion_tokens") or 0)}
                if correct is None:
                    last_err = f"无法解析裁判输出: {content[:120]!r}"
                else:
                    out.update(ok=True, correct=bool(correct), reason=reason)
                    return out
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"[:300]
        if attempt < st["attempts"]:
            time.sleep(2 * attempt)
    out["error"] = last_err
    out["latency_ms"] = int((time.time() - t0) * 1000)
    return out


# --------------------------------------------------------------------------- #
# 输出文件：all.jsonl / correct.jsonl / error.jsonl
# --------------------------------------------------------------------------- #
def read_jsonl(path: Path) -> list:
    rows = []
    if not path.exists():
        return rows
    raw = path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        cut = raw.rfind(b"\n") + 1
        path.write_bytes(raw[:cut])
        raw = raw[:cut]
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def is_correct(row) -> bool:
    """以 judge.correct 为准；裁判失败时回退字符串规则。"""
    j = row.get("judge") or {}
    if j.get("ok") and j.get("correct") is not None:
        return bool(j["correct"])
    import score  # 延迟导入，避免循环
    return bool(score.is_correct(str(row.get("pred") or ""), str(row.get("answer") or "")))


def last_per_item(rows) -> list:
    """同一 item_id 只保留最后一条（与 runner.load_done 语义一致）。"""
    last = {}
    for r in rows:
        key = (str(r.get("framework") or ""), str(r.get("item_id") or ""))
        last[key] = r
    return list(last.values())


def write_splits(run_dir: Path, rows) -> tuple:
    rows = last_per_item(rows)
    correct = [r for r in rows if is_correct(r)]
    error = [r for r in rows if not is_correct(r)]
    write_jsonl(run_dir / "correct.jsonl", correct)
    write_jsonl(run_dir / "error.jsonl", error)
    return len(correct), len(error)


def needs_judge(row) -> bool:
    j = row.get("judge") or {}
    return not (j.get("ok") and j.get("correct") is not None)


def _fw_dirs(d: Path) -> list:
    """output/<run_id>/<framework>/ 子目录（含 all.jsonl 的）。"""
    out = []
    if not d.is_dir():
        return out
    flat = (d / "all.jsonl").exists() or (d / "results.jsonl").exists()
    if flat and not any(x.is_dir() and ((x / "all.jsonl").exists()
                                        or (x / "results.jsonl").exists())
                        for x in d.iterdir()):
        return [d]          # 旧版平铺目录：直接当成一个框架目录
    for p in sorted(d.iterdir()):
        if p.is_dir() and (p / "all.jsonl").exists():
            out.append(p)
    return out


def _rejudge_dir(cfg, fd: Path, args) -> tuple:
    all_path = fd / "all.jsonl"
    rows = read_jsonl(all_path)
    todo = [r for r in rows if args.rejudge or needs_judge(r)]
    if args.limit:
        todo = todo[: args.limit]
    index = {(r.get("framework"), r.get("item_id")): r for r in rows}
    ok_cnt = 0
    for i, row in enumerate(todo, 1):
        res = judge_answer(cfg, row.get("question", ""), row.get("answer", ""),
                           row.get("pred", ""), row.get("language"))
        row["judge"] = {
            "ok": res["ok"],
            "correct": res["correct"],
            "by": "judge" if res["ok"] else "heuristic",
            "model": res["model"],
            "reason": res["reason"],
            "latency_ms": res["latency_ms"],
            "usage": res["usage"],
            "error": res["error"],
            "attempts": res.get("attempts"),
        }
        if res["ok"]:
            ok_cnt += 1
        flag = "✓" if res["ok"] and res["correct"] else ("✗" if res["ok"] else "?")
        print(f"[{fd.name}][{i}/{len(todo)}] {row.get('framework')}:{row.get('item_id')} {flag} "
              f"{res.get('reason', '')[:60]!r}", flush=True)
        if i % 20 == 0:
            write_jsonl(all_path, [index[(r.get("framework"), r.get("item_id"))] for r in rows])
    merged = [index[(r.get("framework"), r.get("item_id"))] for r in rows]
    write_jsonl(all_path, merged)
    n_ok, n_bad = write_splits(fd, merged)
    print(f"[{fd.name}] 完成：成功判定 {ok_cnt}/{len(todo)}；"
          f"correct={n_ok} error={n_bad}", flush=True)
    return ok_cnt, n_ok, n_bad


def main(argv=None):
    ap = argparse.ArgumentParser(description="用 deepseek 裁判给已有结果补判/重判")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--framework", default="all", help="all 或 opencode")
    ap.add_argument("--rejudge", action="store_true", help="全部重判，而不是只补缺失的")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--config", default="")
    ap.add_argument("--set", action="append", default=[])
    args = ap.parse_args(argv)

    cfg = common.load(args.config or None, args.set)
    common.apply_proxy_env(cfg)
    d = common.output_dir(cfg) / args.run_id
    dirs = _fw_dirs(d)
    if args.framework != "all":
        wanted = {x for x in args.framework.split(",") if x}
        dirs = [p for p in dirs if p.name in wanted]
    if not dirs:
        raise SystemExit(f"{d} 下没有 <framework>/all.jsonl（先跑 runner.py）")

    st = settings(cfg)
    print(f"[judge] 框架目录 {[p.name for p in dirs]}；模型={st['model']} "
          f"base={st['base']}", flush=True)
    tot = [0, 0, 0]
    for fd in dirs:
        a, b, c = _rejudge_dir(cfg, fd, args)
        tot[0] += a
        tot[1] += b
        tot[2] += c
    print(f"[judge] 全部完成：成功判定 {tot[0]}；correct={tot[1]} error={tot[2]}；"
          f"目录 {d}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
