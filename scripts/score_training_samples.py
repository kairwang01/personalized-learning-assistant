#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
给本地训练样本评分筛选（智能进化 P4 第一步）。

把 842 条 imported_unreviewed 样本逐条判定 keep/drop，写入 metadata.judge 与
metadata.reviewState（scored_keep / scored_drop），供 distill_persona.py 蒸馏人格画像。

两种模式：
  - 启发式（默认，无需联网/key）：按人格信号、可复用性、是否工程 debug 噪声打分。
    刻意降权 codex_session 的纯工程 dump，避免画像偏向“爱 debug 的工程师”而非 Kair 本人。
  - LLM judge（--llm，需要 AI key）：用模型按固定 rubric 打分，质量更高。

默认 --dry-run 只打印摘要 + 写报告；加 --apply 才回写 jsonl。

用法：
  python3 scripts/score_training_samples.py               # 启发式 dry-run
  python3 scripts/score_training_samples.py --apply       # 启发式回写
  python3 scripts/score_training_samples.py --llm --apply # LLM judge 回写（需 key）
  python3 scripts/score_training_samples.py --limit 50    # 只评前 50 条（试跑/控成本）
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parents[1]


def load_server():
    spec = importlib.util.spec_from_file_location("personal_os_server", PROJECT_DIR / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# 启发式词表
ENGINEERING_NOISE = [
    "traceback", "error:", "npm ", "git ", "def ", "function ", "import ", "const ",
    ".py", ".ts", ".tsx", "stack", "exception", "build", "compile", "stderr", "stdout",
    "node_modules", "==", "warning:", "errno",
]
PERSONA_POS_TAGS = {
    "behavior_pattern", "decision", "memory_intent", "personal_admin",
    "career", "phd", "preference", "time_sensitive",
}
PERSONA_SIGNALS = {
    "prefers_structured_steps", "needs_local_privacy", "asks_for_direct_execution",
    "collects_training_corpus", "research_heavy", "tracks_schedule",
}
PERSONA_PHRASES = ["我偏好", "我喜欢", "我倾向", "以后", "记住", "习惯", "风格", "帮我", "我想", "我要"]


def example_turns_text(ex: dict[str, Any]) -> str:
    parts = []
    for m in ex.get("messages", []):
        if isinstance(m, dict) and m.get("role") in {"user", "assistant"}:
            parts.append(str(m.get("content", "")))
    return "\n".join(parts)


def heuristic_judge(ex: dict[str, Any]) -> dict[str, Any]:
    md = ex.get("metadata", {}) if isinstance(ex.get("metadata"), dict) else {}
    text = example_turns_text(ex)
    low = text.lower()
    chars = len(text)
    tags = set(md.get("tags", []) or ex.get("tags", []) or [])
    signals = set(md.get("signals", []) or ex.get("signals", []) or [])
    src = md.get("source", "")

    persona = len((PERSONA_POS_TAGS & tags) | (PERSONA_SIGNALS & signals))
    if any(p in text for p in PERSONA_PHRASES):
        persona += 1
    persona = min(5, persona)

    noise_hits = sum(1 for w in ENGINEERING_NOISE if w in low)
    is_eng_dump = src == "codex_session" and persona == 0 and (noise_hits >= 4 or chars > 4000)
    reusability = 5 if 80 <= chars <= 2500 else (3 if chars <= 6000 else 1)
    keep = (persona >= 2 or (reusability >= 4 and persona >= 1)) and not is_eng_dump

    if persona >= 2:
        reason = "人格信号充足（偏好/决策/风格）"
    elif keep:
        reason = "简洁可复用的真实问答"
    elif is_eng_dump:
        reason = "codex 工程 debug 噪声，降权丢弃（避免画像偏工程师）"
    else:
        reason = "人格信号弱/过长，暂不保留"
    return {"persona_signal": persona, "reusability": reusability, "privacy_risk": 1,
            "keep": bool(keep), "reason": reason, "judge": "heuristic"}


JUDGE_SYSTEM = (
    "你是 Kair 的训练样本评审。判断每条历史聊天样本是否值得保留来塑造 Kair 的专属助手人格。"
    "保留标准：体现 Kair 的真实偏好、表达风格、决策模式、长期目标、工作流习惯。"
    "丢弃标准：纯工程 debug/报错/代码 dump、与人格无关的一次性技术问答、过长杂乱。"
    "对每条返回 JSON：{\"i\":序号,\"persona_signal\":0-5,\"reusability\":0-5,\"privacy_risk\":0-5,"
    "\"keep\":true/false,\"reason\":\"一句话\"}。只返回 JSON 数组，不要多余文字。"
)


def llm_judge_batch(server, batch: list[tuple[int, dict[str, Any]]], model: str) -> dict[int, dict[str, Any]]:
    items = []
    for i, ex in batch:
        text = example_turns_text(ex)[:1800]
        items.append({"i": i, "source": ex.get("metadata", {}).get("source", ""), "text": text})
    payload = {"model": model, "temperature": 0,
               "messages": [{"role": "system", "content": JUDGE_SYSTEM},
                            {"role": "user", "content": json.dumps(items, ensure_ascii=False)}]}
    data = server._post_chat(payload, timeout=120)
    content = data["choices"][0]["message"].get("content") or "[]"
    start, end = content.find("["), content.rfind("]")
    arr = json.loads(content[start:end + 1]) if start >= 0 and end > start else []
    out: dict[int, dict[str, Any]] = {}
    for r in arr:
        if isinstance(r, dict) and "i" in r:
            out[int(r["i"])] = {
                "persona_signal": int(r.get("persona_signal", 0)),
                "reusability": int(r.get("reusability", 0)),
                "privacy_risk": int(r.get("privacy_risk", 0)),
                "keep": bool(r.get("keep", False)),
                "reason": str(r.get("reason", ""))[:200], "judge": "llm:" + model}
    return out


def warn_if_server_running() -> None:
    import socket
    port = int(os.environ.get("PORT", "8765"))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            print(f"[警告] 检测到 server 正在 127.0.0.1:{port} 运行；--apply 回写 jsonl 可能与其并发读冲突。"
                  "建议先停掉 server 再 --apply。")
    except OSError:
        pass


def rewrite_training(path: Path, examples: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="examples.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for ex in examples:
                f.write(json.dumps(ex, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main() -> int:
    ap = argparse.ArgumentParser(description="给本地训练样本评分筛选（启发式或 LLM judge）。")
    ap.add_argument("--apply", action="store_true", help="回写 jsonl（默认 dry-run 只打印+写报告）")
    ap.add_argument("--llm", action="store_true", help="用 LLM judge（需要 AI key）")
    ap.add_argument("--model", default=None, help="覆盖模型名")
    ap.add_argument("--limit", type=int, default=0, help="只评前 N 条")
    ap.add_argument("--rescore", action="store_true", help="对已评分的也重新评")
    args = ap.parse_args()

    server = load_server()
    server.read_state()  # 触发 trainingExamples 从 state 迁移到 jsonl（幂等、安全）
    examples = server.load_training_examples(force=True)
    if not examples:
        print("没有训练样本可评分。"); return 0

    def needs_score(ex):
        rs = ex.get("metadata", {}).get("reviewState")
        return args.rescore or rs in (None, "imported_unreviewed")

    targets = [(i, ex) for i, ex in enumerate(examples) if needs_score(ex)]
    if args.limit:
        targets = targets[:args.limit]
    if not targets:
        print("没有待评分样本（全部已评，加 --rescore 重评）。"); return 0

    use_llm = args.llm and bool(server.AI_KEY)
    if args.llm and not server.AI_KEY:
        print("[提示] 指定了 --llm 但未配置 AI key，自动回退启发式。")
    model = args.model or server.AI_MODEL

    judged = 0
    if use_llm:
        for k in range(0, len(targets), 8):
            batch = targets[k:k + 8]
            try:
                res = llm_judge_batch(server, batch, model)
            except Exception as exc:
                print(f"[LLM batch {k} 失败，回退启发式] {exc}")
                res = {}
            for i, ex in batch:
                j = res.get(i) or heuristic_judge(ex)
                ex.setdefault("metadata", {})["judge"] = j
                ex["metadata"]["reviewState"] = "scored_keep" if j["keep"] else "scored_drop"
                judged += 1
    else:
        for i, ex in targets:
            j = heuristic_judge(ex)
            ex.setdefault("metadata", {})["judge"] = j
            ex["metadata"]["reviewState"] = "scored_keep" if j["keep"] else "scored_drop"
            judged += 1

    kept = sum(1 for _, ex in targets if ex["metadata"]["reviewState"] == "scored_keep")
    by_src_keep = Counter(ex["metadata"].get("source", "?") for _, ex in targets
                          if ex["metadata"]["reviewState"] == "scored_keep")
    by_src_all = Counter(ex["metadata"].get("source", "?") for _, ex in targets)
    summary = {
        "mode": "llm:" + model if use_llm else "heuristic",
        "scored": judged, "kept": kept, "dropped": judged - kept,
        "keepRateBySource": {s: f"{by_src_keep[s]}/{by_src_all[s]}" for s in by_src_all},
        "applied": bool(args.apply),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if args.apply:
        warn_if_server_running()
        rewrite_training(server.TRAINING_PATH, examples)
        reports = server.DATA_DIR / "score_reports"
        reports.mkdir(parents=True, exist_ok=True)
        stamp = server.now_iso().replace(":", "-")  # 带时分秒，避免同日多次 --apply 互相覆盖
        (reports / f"score-{stamp}.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n已回写 {server.TRAINING_PATH}")
    else:
        print("\n（dry-run，未回写。确认后加 --apply。）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
