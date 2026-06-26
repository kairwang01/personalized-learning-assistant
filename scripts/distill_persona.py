#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从保留的训练样本蒸馏 Kair 的“人格画像”（智能进化 P4 第二步）。

把 scored_keep 的样本浓缩成一段持续更新的人格描述，写入
state.profile.personaProfile，由 build_system_prompt 注入每轮系统提示——
这是“不微调也能进化”的务实主线：助手越用越像 Kair。

两种模式：
  - 启发式（默认，无需 key）：聚合高频 tag/signal + 抽取代表性诉求原话，拼成画像。
  - LLM 蒸馏（--llm，需要 key）：map-reduce 让模型提炼偏好/风格/目标/决策模式。

默认 --dry-run 只打印；加 --apply 才写入 state.profile.personaProfile。

用法：
  python3 scripts/distill_persona.py                # 启发式 dry-run
  python3 scripts/distill_persona.py --apply        # 启发式写入
  python3 scripts/distill_persona.py --llm --apply  # LLM 蒸馏写入（需 key）
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parents[1]

SIGNAL_LABELS = {
    "prefers_structured_steps": "喜欢分步骤/清单/可执行拆解",
    "needs_local_privacy": "强调本地优先、数据隐私不上传",
    "asks_for_direct_execution": "倾向让助手直接动手执行而非空谈",
    "collects_training_corpus": "持续收集聊天语料用于训练专属模型",
    "research_heavy": "研究/论文密集",
    "tracks_schedule": "重视日程与时间安排",
}
TAG_LABELS = {
    "behavior_pattern": "行为模式", "decision": "决策取舍", "memory_intent": "长期记忆意图",
    "personal_admin": "个人事务(签证/银行/报税等)", "career": "职业/求职", "phd": "博士申请",
    "schedule": "日程安排", "training_data": "训练数据", "paper_reading": "论文阅读",
    "time_sensitive": "时间敏感",
}
PERSONA_PHRASES = ["我偏好", "我喜欢", "我倾向", "以后", "记住", "习惯", "风格", "帮我", "我想", "我要", "不要"]


def load_server():
    spec = importlib.util.spec_from_file_location("personal_os_server", PROJECT_DIR / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def first_user_text(ex: dict[str, Any]) -> str:
    for m in ex.get("messages", []):
        if isinstance(m, dict) and m.get("role") == "user":
            return str(m.get("content", "")).strip()
    return ""


def select_kept(examples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept = [e for e in examples if e.get("metadata", {}).get("reviewState") == "scored_keep"]
    if kept:
        return kept
    # 还没评分过：退化为取带人格 tag/signal 的样本，避免画像被工程噪声主导
    persona_tags = set(TAG_LABELS) | {"preference"}
    persona_sigs = set(SIGNAL_LABELS)
    return [e for e in examples
            if (set(e.get("tags") or e.get("metadata", {}).get("tags", [])) & persona_tags)
            or (set(e.get("signals") or e.get("metadata", {}).get("signals", [])) & persona_sigs)] or examples


def heuristic_distill(server, kept: list[dict[str, Any]]) -> dict[str, Any]:
    sig_counter: Counter[str] = Counter()
    tag_counter: Counter[str] = Counter()
    asks: list[str] = []
    for ex in kept:
        # 从样本实际文本派生 signals/tags（导入样本的内联 signals 是固定占位值、无区分度）。
        text = "\n".join(str(m.get("content", "")) for m in ex.get("messages", [])
                         if isinstance(m, dict) and m.get("role") in {"user", "assistant"})
        sig_counter.update(server.derive_signals(text))
        tag_counter.update(server.derive_tags(text))
        ut = first_user_text(ex)
        if 6 <= len(ut) <= 140 and any(p in ut for p in PERSONA_PHRASES):
            asks.append(ut)

    top_sigs = [s for s, _ in sig_counter.most_common(6) if s in SIGNAL_LABELS]
    top_tags = [t for t, _ in tag_counter.most_common(8) if t in TAG_LABELS]
    sample_asks = list(dict.fromkeys(asks))[:8]

    lines = []
    if top_sigs:
        lines.append("沟通与工作风格：" + "；".join(SIGNAL_LABELS[s] for s in top_sigs) + "。")
    if top_tags:
        lines.append("长期关注领域：" + "、".join(TAG_LABELS[t] for t in top_tags) + "。")
    if sample_asks:
        lines.append("反复出现的诉求（样本原话节选）：" + " / ".join(a[:60] for a in sample_asks))
    summary = "\n".join(lines) or "样本不足以蒸馏稳定人格，先继续积累。"
    return {
        "source": "heuristic",
        "basedOn": len(kept),
        "traits": {"topSignals": top_sigs, "topTags": top_tags, "sampleAsks": sample_asks},
        "summary": summary,
    }


MAP_SYSTEM = ("从下面这批 Kair 的历史聊天里，提炼 3-5 条能代表他的特征："
              "偏好、表达风格、长期目标、决策模式、工作流习惯。每条一句话，只返回 JSON 字符串数组。")
REDUCE_SYSTEM = ("把这些零散特征合并、去重，写成一段连贯的 Kair 人格画像（中文，<=350 字），"
                 "覆盖：沟通/工作风格、长期关注、决策与协作偏好。只返回这段画像文本。")


def llm_distill(server, kept: list[dict[str, Any]], model: str) -> dict[str, Any]:
    texts = []
    for ex in kept:
        for m in ex.get("messages", []):
            if isinstance(m, dict) and m.get("role") in {"user", "assistant"}:
                texts.append(f"{m['role']}: {str(m.get('content',''))[:400]}")
    # 分块 map
    chunk_size = 40
    traits: list[str] = []
    for k in range(0, len(texts), chunk_size):
        chunk = "\n".join(texts[k:k + chunk_size])[:6000]
        try:  # 单块失败（网络/限流/非法响应）只跳过该块，不让整个蒸馏崩
            data = server._post_chat({"model": model, "temperature": 0.2,
                                      "messages": [{"role": "system", "content": MAP_SYSTEM},
                                                   {"role": "user", "content": chunk}]}, timeout=120)
            content = data["choices"][0]["message"].get("content") or "[]"
            s, e = content.find("["), content.rfind("]")
            arr = json.loads(content[s:e + 1]) if s >= 0 and e > s else []
            traits.extend(str(x) for x in arr if isinstance(x, str))
        except Exception as exc:
            print(f"[map 分块 {k} 失败，跳过] {exc}")
            continue
        if len(traits) >= 40:
            break
    traits = list(dict.fromkeys(traits))
    if not traits:  # map 全失败 → 回退启发式，绝不崩
        print("[LLM map 全部失败，回退启发式蒸馏]")
        return heuristic_distill(server, kept)
    # reduce
    try:
        data = server._post_chat({"model": model, "temperature": 0.3,
                                  "messages": [{"role": "system", "content": REDUCE_SYSTEM},
                                               {"role": "user", "content": json.dumps(traits, ensure_ascii=False)}]},
                                 timeout=120)
        summary = (data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:
        print(f"[reduce 失败，改用已提炼特征拼接] {exc}")
        summary = "；".join(traits[:12])
    return {"source": "llm:" + model, "basedOn": len(kept),
            "traits": {"extracted": traits[:30]}, "summary": summary or "；".join(traits[:12])}


def warn_if_server_running() -> None:
    import os
    import socket
    port = int(os.environ.get("PORT", "8765"))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            print(f"[警告] 检测到 server 正在 127.0.0.1:{port} 运行；--apply 写 state 可能与其并发写冲突。"
                  "建议先停掉 server 再 --apply。")
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="从保留样本蒸馏 Kair 人格画像，写入 profile.personaProfile。")
    ap.add_argument("--apply", action="store_true", help="写入 state（默认 dry-run）")
    ap.add_argument("--llm", action="store_true", help="用 LLM map-reduce 蒸馏（需 key）")
    ap.add_argument("--model", default=None)
    args = ap.parse_args()

    server = load_server()
    state = server.read_state()
    examples = server.load_training_examples(force=True)
    kept = select_kept(examples)
    if not kept:
        print("没有可用样本。"); return 0

    use_llm = args.llm and bool(server.AI_KEY)
    if args.llm and not server.AI_KEY:
        print("[提示] 指定了 --llm 但未配置 AI key，自动回退启发式。")
    persona = (llm_distill(server, kept, args.model or server.AI_MODEL)
               if use_llm else heuristic_distill(server, kept))
    persona["updatedAt"] = server.now_iso()

    print(json.dumps({"basedOn": persona["basedOn"], "source": persona["source"]},
                     ensure_ascii=False, indent=2))
    print("\n=== 人格画像 ===\n" + persona["summary"])

    if args.apply:
        warn_if_server_running()
        with server.STATE_LOCK:
            fresh = server.read_state()
            fresh.setdefault("profile", {})["personaProfile"] = persona
            server.write_state(fresh)
        print(f"\n已写入 profile.personaProfile（基于 {persona['basedOn']} 条样本），下轮聊天起注入系统提示。")
    else:
        print("\n（dry-run，未写入。确认后加 --apply。）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
