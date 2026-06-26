#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Personal OS 本地个人助手

本地功能：
  1. 托管 index.html
  2. 把日程、聊天、资料导入、复盘队列和训练样本写到本机 JSON
  3. 可选代理 OpenAI-compatible chat completions，key 只在服务器端读取
  4. 无 key 时使用本地规则回复，仍然完成记录和数据整理
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import ssl
import functools
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


HERE = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PERSONAL_OS_DATA_DIR", HERE / "data"))
EXPORT_DIR = Path(os.environ.get("PERSONAL_OS_EXPORT_DIR", HERE / "exports"))
STATE_PATH = DATA_DIR / "assistant_state.json"
PORT = int(os.environ.get("PORT", "8765"))

AI_BASE = os.environ.get("AI_BASE", "https://ai.gogosling.ca/v1").rstrip("/")
AI_KEY = os.environ.get("GOGOSLING_KEY") or os.environ.get("OPENAI_API_KEY") or ""
AI_MODEL = os.environ.get("AI_MODEL", "auto")
VERIFY_TLS = True

MAX_MESSAGES = 240
MAX_CAPTURES = 800
MAX_LIBRARY_ITEMS = 300
MAX_TASKS = 500
MAX_TOOL_RUNS = 500
try:
    MAX_AGENT_STEPS = max(1, int(os.environ.get("MAX_AGENT_STEPS", "6")))
except (ValueError, TypeError):
    MAX_AGENT_STEPS = 6

# trainingExamples 从热状态文件移出，改存独立 append-only jsonl，
# 避免每次 write_state 重写数十 MB（实测 842 条样本占 state 的 ~100%）。
TRAINING_DIR = Path(os.environ.get("PERSONAL_OS_TRAINING_DIR", str(DATA_DIR / "training")))
TRAINING_PATH = TRAINING_DIR / "examples.jsonl"
AUDIT_PATH = DATA_DIR / "audit.log"

# 串行化所有 read-modify-write，消除 ThreadingHTTPServer 并发写丢更新。
# RLock 可重入：handler 持锁时内部再调 read_state/write_state 不会自锁。
STATE_LOCK = threading.RLock()

# 运行时探测到的 provider function-calling 能力：None=未探测，True/False=已知。
_TOOLCALL_SUPPORT = None

# trainingExamples 的进程内缓存（按文件 mtime 失效），避免每轮检索重读整份 jsonl。
_TRAINING_CACHE = None
_TRAINING_CACHE_MTIME = None

# BM25 检索索引的进程内缓存（按候选集签名失效）：(candidates, index)。
_BM25_CACHE = None
_BM25_SIG = None
_BM25_LOCK = threading.Lock()  # 保护 _BM25_CACHE/_BM25_SIG 的读-改-读，phase2 锁外路径也会触碰
# 单调递增的状态版本号；每次 write_state 自增，纳入 BM25 签名，
# 让"不改列表长度的就地编辑"（如改 task 字段、丢弃 capture）也能让索引失效。
_STATE_REV = 0


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today_id() -> str:
    return datetime.now().astimezone().date().isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    TRAINING_DIR.mkdir(parents=True, exist_ok=True)


def ssl_context(verify: bool) -> ssl.SSLContext:
    if not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def urlopen_safe(req: urllib.request.Request | str, timeout: int):
    # 始终校验 TLS 证书。旧实现会在一次 SSLError 后把全局 VERIFY_TLS 永久置 False，
    # 让进程后续所有出站请求都不再校验证书——这是 MITM 注入隐患（会污染 library/记忆/
    # 甚至带 key 的 API 调用），已移除该自动降级。
    return urllib.request.urlopen(req, timeout=timeout, context=ssl_context(True))


def default_state() -> dict[str, Any]:
    now = now_iso()
    return {
        "version": "personal-os.local.v1",
        "createdAt": now,
        "updatedAt": now,
        "profile": {
            "ownerName": "Kair",
            "mode": "本地优先·个性化学习修正助手",
            "privacyMode": True,
            "dataPath": str(STATE_PATH),
            "assistantStyle": [
                "1对1老师风格",
                "对话修正",
                "学习节奏感知",
                "行为模式感知",
                "证据优先",
                "隐私保护",
            ],
            "learningTracks": [
                {
                    "id": "pte_core",
                    "name": "PTE Core",
                    "purpose": "服务 PGWP/PR 的英语能力与考试准备",
                    "targets": ["CLB 7 底线", "CLB 9+ 冲刺目标"],
                    "routine": "先诊断，再按 speaking/writing/reading/listening 做每日练习、错题库和模考复盘。",
                },
                {
                    "id": "phd_2027",
                    "name": "博士学习",
                    "purpose": "推进 2027 PhD 研究定位、论文精读、导师匹配和申请材料",
                    "direction": "Closed-loop reflective AI agents for decision support in financial and business platforms",
                    "routine": "围绕论文阅读、RP/SOP/CV/fit note 和导师池做短周期迭代。",
                },
            ],
            "exportSchema": "personal-os.chatml-jsonl.v1",
        },
        "today": {
            "date": today_id(),
            "timezone": time.tzname[0],
            "focus": "PTE Core 启动诊断 + 博士研究定位持续推进；通过 1 对 1 对话修正学习方式。",
            "agenda": [
                {
                    "id": new_id("agenda"),
                    "start": "09:30",
                    "end": "10:00",
                    "title": "早晨规划",
                    "type": "personal",
                    "notes": "确认今天最重要的 1-3 件事。",
                    "done": False,
                },
                {
                    "id": new_id("agenda"),
                    "start": "14:00",
                    "end": "15:30",
                    "title": "深度工作时段",
                    "type": "focus",
                    "notes": "处理需要长时间注意力的写作、研究或工程任务。",
                    "done": False,
                },
                {
                    "id": new_id("agenda"),
                    "start": "21:30",
                    "end": "22:00",
                    "title": "日终复盘",
                    "type": "review",
                    "notes": "结束今天，整理未复盘记录并筛选训练数据。",
                    "done": False,
                },
            ],
        },
        "messages": [
            {
                "id": new_id("msg"),
                "role": "assistant",
                "content": "我会作为你的本地个性化学习助手工作：前期由你在聊天框里不断纠正我，我负责像 1 对 1 老师一样追问、修正、记录你的学习模式，并把高价值纠正保存在本机。",
                "createdAt": now,
                "tags": ["system_seed"],
                "signals": ["local_first", "privacy_mode"],
            }
        ],
        "captures": [],
        "library": [],
        "tasks": [],
        "trainingExamples": [],
        "dailyReviews": [],
        "toolRuns": [],
    }


def normalize_state(state: dict[str, Any]) -> dict[str, Any]:
    base = default_state()
    for key, value in base.items():
        state.setdefault(key, value)
    state["profile"].setdefault("dataPath", str(STATE_PATH))
    state["profile"].setdefault("exportSchema", "personal-os.chatml-jsonl.v1")
    state["profile"].setdefault("assistantStyle", base["profile"]["assistantStyle"])
    state["profile"].setdefault("learningTracks", base["profile"]["learningTracks"])
    state["today"].setdefault("date", today_id())
    state["today"].setdefault("agenda", [])
    state.setdefault("messages", [])
    state.setdefault("captures", [])
    state.setdefault("library", [])
    state.setdefault("tasks", [])
    state.setdefault("trainingExamples", [])
    state.setdefault("dailyReviews", [])
    state.setdefault("toolRuns", [])
    return state


def read_state() -> dict[str, Any]:
    ensure_dirs()
    if not STATE_PATH.exists():
        state = default_state()
        write_state(state)
        return state
    try:
        with STATE_PATH.open("r", encoding="utf-8") as f:
            state = normalize_state(json.load(f))
        if state.get("trainingExamples"):
            # 迁移即写盘——必须在锁内。否则 GET /api/state 这类无锁读路径会变成无锁
            # 写者，与持锁的 POST 端点并发 os.replace 互相覆盖、静默丢更新。
            with STATE_LOCK:
                migrate_training_out_of_state(state)
                write_state(state)
        return state
    except Exception:
        backup = STATE_PATH.with_suffix(f".broken-{int(time.time())}.json")
        STATE_PATH.rename(backup)
        state = default_state()
        state["captures"].append(
            make_capture(
                "system_event",
                "Recovered from unreadable state file",
                f"旧状态文件无法读取，已备份到 {backup.name}",
                ["system_recovery"],
                ["data_safety"],
                {"backup": str(backup)},
            )
        )
        write_state(state)
        return state


def write_state(state: dict[str, Any]) -> None:
    global _STATE_REV
    _STATE_REV += 1  # 任何状态写入都让 BM25 索引签名变化，覆盖就地编辑导致的陈旧索引
    ensure_dirs()
    if state.get("trainingExamples"):
        # 保险：任何代码路径若把训练样本塞回 state，也确保热文件不被它撑大。
        migrate_training_out_of_state(state)
    state["updatedAt"] = now_iso()
    state["messages"] = state.get("messages", [])[-MAX_MESSAGES:]
    state["captures"] = state.get("captures", [])[-MAX_CAPTURES:]
    state["library"] = state.get("library", [])[-MAX_LIBRARY_ITEMS:]
    state["tasks"] = state.get("tasks", [])[-MAX_TASKS:]
    state["toolRuns"] = state.get("toolRuns", [])[-MAX_TOOL_RUNS:]
    fd, tmp_name = tempfile.mkstemp(prefix="assistant_state.", suffix=".tmp", dir=str(DATA_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_name, STATE_PATH)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def read_json_body(handler: SimpleHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0") or "0")
    raw = handler.rfile.read(length) if length else b"{}"
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("无效的 JSON 请求体") from exc


def derive_tags(text: str, source: str = "personal_chat") -> list[str]:
    lower = text.lower()
    tags: list[str] = [source]
    rules = [
        ("schedule", ["日程", "会议", "上课", "预约", "deadline", "calendar", "schedule", "meeting", "remind", "reminder"]),
        ("behavior_pattern", ["习惯", "模式", "偏好", "风格", "behavior", "pattern", "preference", "style"]),
        ("learning", ["学习", "学", "复习", "备考", "课程", "知识点", "练习", "补习", "老师", "tutor", "study", "learn"]),
        ("pte", ["pte", "pte core", "pte academic", "pearson", "clb", "移民英语", "英语考试", "口语", "听力", "听写", "模考", "错题"]),
        ("correction_loop", ["纠正", "修正", "改正", "校准", "反馈", "批改", "讲错", "不对", "错了", "correct", "feedback"]),
        ("training_data", ["训练", "微调", "finetune", "fine-tune", "jsonl", "dataset", "模型自定义"]),
        ("paper_reading", ["论文", "paper", "arxiv", "journal", "citation", "abstract"]),
        ("phd", ["phd", "doctoral", "博士", "博士学习", "导师", "套磁", "研究计划", "research proposal", "rp", "sop", "fit note", "金融llm", "reflective agent", "香港"]),
        ("career", ["简历", "career", "面试", "offer", "工作", "实习"]),
        ("personal_admin", ["签证", "pr", "pgwp", "银行", "账单", "报税", "租房"]),
        ("decision", ["决定", "选择", "取舍", "优先级", "decision", "priority"]),
        ("time_sensitive", ["今天", "明天", "本周", "下周", "今晚", "上午", "下午", "today", "tomorrow"]),
        ("memory_intent", ["记住", "记录", "保存", "以后", "长期", "remember", "store"]),
    ]
    for tag, words in rules:
        if any(word in lower for word in words) and tag not in tags:
            tags.append(tag)
    return tags


def derive_signals(text: str) -> list[str]:
    lower = text.lower()
    signals: list[str] = []
    checks = [
        ("prefers_structured_steps", ["步骤", "清单", "计划", "拆解", "step", "checklist"]),
        ("asks_for_direct_execution", ["直接", "帮我做", "构建", "迁移", "重建", "执行"]),
        ("needs_local_privacy", ["本地", "隐私", "不要上传", "local", "private"]),
        ("tracks_schedule", ["日程", "会议", "deadline", "schedule", "remind", "reminder"]),
        ("collects_training_corpus", ["训练", "jsonl", "数据集", "fine-tune", "finetune"]),
        ("uses_learning_corrections", ["纠正", "修正", "改正", "校准", "反馈", "批改", "错了", "correct", "feedback"]),
        ("expects_one_on_one_tutoring", ["1对1", "一对一", "老师", "补习", "讲解", "tutor", "teacher"]),
        ("research_heavy", ["论文", "研究", "citation", "arxiv"]),
        ("pte_core_drill", ["pte", "clb", "read aloud", "repeat sentence", "wfd", "口语", "听写", "模考", "错题"]),
        ("phd_research_progress", ["博士", "导师", "套磁", "研究定位", "research proposal", "rp", "sop", "fit note", "financial llm", "reflective agent"]),
    ]
    for signal, words in checks:
        if any(word in lower for word in words):
            signals.append(signal)
    if ("pte" in lower or "clb" in lower) and any(word in lower for word in ["博士", "phd", "导师", "研究计划", "research proposal", "sop", "rp"]):
        signals.append("dual_track_learning_plan")
    if not signals:
        signals.append("general_context")
    return signals


def keyword_set(text: str) -> set[str]:
    lower = text.lower()
    terms = set(re.findall(r"[a-z0-9_]{2,}", lower))
    anchors = [
        "日程", "安排", "任务", "待办", "记忆", "记住", "保存", "偏好", "习惯", "模式",
        "训练", "样本", "工具", "验证", "审查", "论文", "博士", "申请", "复盘", "本地",
        "隐私", "证据", "执行", "纠正", "修正", "校准", "老师", "补习", "学习",
        "pte", "pte core", "clb", "英语考试", "错题", "模考", "口语", "听写", "rp", "sop",
        "导师", "套磁", "博士学习", "研究定位", "cursor", "claude", "codex", "chatgpt", "jsonl",
    ]
    for anchor in anchors:
        if anchor in lower:
            terms.add(anchor)
    terms.update(derive_tags(text))
    terms.update(derive_signals(text))
    return {term for term in terms if len(term) >= 2}


def clip_text(text: str, limit: int = 420) -> str:
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    return cleaned[:limit].rstrip() + ("..." if len(cleaned) > limit else "")


def training_example_text(example: dict[str, Any]) -> str:
    parts: list[str] = []
    for msg in example.get("messages", []):
        if isinstance(msg, dict) and msg.get("role") in {"user", "assistant"}:
            parts.append(f"{msg.get('role')}: {msg.get('content', '')}")
    return "\n".join(parts)


def load_training_examples(force: bool = False) -> list[dict[str, Any]]:
    """读取移出热状态的训练样本（按文件 mtime 做进程内缓存）。"""
    global _TRAINING_CACHE, _TRAINING_CACHE_MTIME
    if not TRAINING_PATH.exists():
        _TRAINING_CACHE, _TRAINING_CACHE_MTIME = [], None
        return []
    stat = TRAINING_PATH.stat()
    sig = (stat.st_mtime_ns, stat.st_size)  # 纳秒+大小，降低同秒写后读命中陈旧缓存的概率
    if not force and _TRAINING_CACHE is not None and _TRAINING_CACHE_MTIME == sig:
        return _TRAINING_CACHE
    items: list[dict[str, Any]] = []
    with TRAINING_PATH.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                items.append(obj)
    _TRAINING_CACHE, _TRAINING_CACHE_MTIME = items, sig
    return items


def append_training_examples(examples: list[dict[str, Any]]) -> int:
    """追加训练样本到 jsonl（按 id 去重），返回实际新增条数。"""
    global _TRAINING_CACHE, _TRAINING_CACHE_MTIME
    if not examples:
        return 0
    ensure_dirs()
    existing_ids = {e.get("id") for e in load_training_examples() if e.get("id")}
    fresh = [e for e in examples if e.get("id") and e.get("id") not in existing_ids]
    if not fresh:
        return 0
    with TRAINING_PATH.open("a", encoding="utf-8") as f:
        for ex in fresh:
            f.write(json.dumps(ex, ensure_ascii=False) + "\n")
    _TRAINING_CACHE, _TRAINING_CACHE_MTIME = None, None  # 失效，下次重读
    return len(fresh)


def migrate_training_out_of_state(state: dict[str, Any]) -> int:
    """把内联在 state 里的 trainingExamples 迁出到 jsonl 并清空，返回迁移条数。幂等。"""
    inline = state.get("trainingExamples") or []
    if not inline:
        return 0
    added = append_training_examples(inline)
    state["trainingExamples"] = []
    store = state.setdefault("profile", {}).setdefault("trainingStore", {})
    store["path"] = str(TRAINING_PATH)
    store["migratedTotal"] = int(store.get("migratedTotal", 0)) + added
    return added


def memory_candidates(state: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for cap in state.get("captures", []):
        if cap.get("status") == "discarded":
            continue  # 已在复盘中丢弃的记录不应再被检索召回
        content = str(cap.get("content", ""))
        items.append(
            {
                "id": cap.get("id"),
                "kind": "capture",
                "source": cap.get("source"),
                "title": cap.get("title") or cap.get("source") or "原始记录",
                "createdAt": cap.get("createdAt"),
                "tags": cap.get("tags", []),
                "signals": cap.get("signals", []),
                "text": content,
            }
        )
    for task in state.get("tasks", []):
        content = "\n".join([task.get("title", ""), task.get("detail", ""), task.get("nextStep", "")])
        items.append(
            {
                "id": task.get("id"),
                "kind": "task",
                "source": task.get("source"),
                "title": task.get("title") or "任务",
                "createdAt": task.get("createdAt"),
                "tags": task.get("tags", []),
                "signals": task.get("signals", []),
                "text": content,
            }
        )
    for item in state.get("library", []):
        content = "\n".join([item.get("title", ""), item.get("note", ""), item.get("content", "")])
        items.append(
            {
                "id": item.get("id"),
                "kind": "library",
                "source": item.get("source"),
                "title": item.get("title") or "资料条目",
                "createdAt": item.get("createdAt"),
                "tags": derive_tags(content, item.get("source", "library")),
                "signals": derive_signals(content),
                "text": content,
            }
        )
    for example in load_training_examples():
        metadata = example.get("metadata", {}) if isinstance(example.get("metadata"), dict) else {}
        content = training_example_text(example)
        items.append(
            {
                "id": example.get("id"),
                "kind": "training_example",
                "source": metadata.get("source") or "training",
                "title": f"训练样本 {example.get('id', '')}".strip(),
                "createdAt": example.get("createdAt"),
                "tags": example.get("tags", metadata.get("tags", [])),
                "signals": example.get("signals", metadata.get("signals", [])),
                "text": content,
            }
        )
    return items


def _tokenize(text: str) -> list[str]:
    """分词：英文/数字词 + 中文单字 + 中文 run 内相邻 bigram（让中文也能被 BM25 检索）。"""
    lower = (text or "").lower()
    tokens = re.findall(r"[a-z0-9_]+", lower)  # 含单字符 ASCII（如 C/R/单数字），消除召回缺口
    for run in re.findall(r"[一-鿿]+", lower):
        tokens.extend(run)  # 单字
        tokens.extend(run[i:i + 2] for i in range(len(run) - 1))  # 相邻双字
    return tokens


def _candidate_haystack(item: dict[str, Any]) -> str:
    return "\n".join([
        str(item.get("title", "")),
        str(item.get("source", "")),
        " ".join(map(str, item.get("tags", []))),
        " ".join(map(str, item.get("signals", []))),
        str(item.get("text", ""))[:4000],
    ])


def _build_bm25(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    docs: list[dict[str, Any]] = []
    df: dict[str, int] = {}
    for c in candidates:
        toks = _tokenize(_candidate_haystack(c))
        tf: dict[str, int] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        docs.append({"cand": c, "tf": tf, "len": len(toks)})
        for t in tf:
            df[t] = df.get(t, 0) + 1
    n = len(docs) or 1
    avgdl = (sum(d["len"] for d in docs) / n) or 1.0
    idf = {t: math.log(1 + (n - freq + 0.5) / (freq + 0.5)) for t, freq in df.items()}
    return {"docs": docs, "idf": idf, "avgdl": avgdl, "n": n}


def _bm25_score(q_terms: set[str], doc: dict[str, Any], idf: dict[str, float],
                avgdl: float, k1: float = 1.5, b: float = 0.75) -> float:
    tf = doc["tf"]
    dl = doc["len"] or 1
    score = 0.0
    for t in q_terms:
        f = tf.get(t, 0)
        if not f:
            continue
        score += idf.get(t, 0.0) * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avgdl))
    return score


def _training_sig() -> Any:
    try:
        st = TRAINING_PATH.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def retrieve_memory_context(query: str, state: dict[str, Any], limit: int = 6) -> list[dict[str, Any]]:
    """混合检索：BM25(IDF + 文档长度归一化，消除长文偏置、支持中文) + tag/signal 加权 + 时间近因。
    保持返回 shape 不变（id/kind/source/title/createdAt/score/tags/signals/excerpt）。"""
    global _BM25_CACHE, _BM25_SIG
    if not (query or "").strip():
        return []
    # 签名纳入 _STATE_REV（每次 write_state 自增），覆盖不改列表长度的就地编辑。
    sig = (_training_sig(), _STATE_REV)
    with _BM25_LOCK:  # phase2 锁外路径也会进来；保护 (cache, sig) 成对读写
        if _BM25_CACHE is None or _BM25_SIG != sig:
            candidates = memory_candidates(state)
            _BM25_CACHE = (candidates, _build_bm25(candidates))
            _BM25_SIG = sig
        _, index = _BM25_CACHE
    q_terms = set(_tokenize(query))
    if not q_terms:
        return []
    query_tags = set(derive_tags(query))
    query_signals = set(derive_signals(query))

    ranked: list[tuple[float, dict[str, Any]]] = []
    for doc in index["docs"]:
        c = doc["cand"]
        score = _bm25_score(q_terms, doc, index["idf"], index["avgdl"])
        score += len(query_tags.intersection(set(c.get("tags", [])))) * 1.5
        score += len(query_signals.intersection(set(c.get("signals", [])))) * 1.0
        if score > 0:
            ranked.append((score, c))

    ranked.sort(key=lambda pair: (pair[0], str(pair[1].get("createdAt", ""))), reverse=True)
    context: list[dict[str, Any]] = []
    seen: set[str] = set()
    for score, item in ranked:
        item_id = str(item.get("id") or "")
        if item_id in seen:
            continue
        seen.add(item_id)
        context.append({
            "id": item_id,
            "kind": item.get("kind"),
            "source": item.get("source"),
            "title": item.get("title"),
            "createdAt": item.get("createdAt"),
            "score": round(score, 3),
            "tags": item.get("tags", [])[:8],
            "signals": item.get("signals", [])[:8],
            "excerpt": clip_text(str(item.get("text", "")), 520),
        })
        if len(context) >= limit:
            break
    return context


def make_tool_run(name: str, status: str, summary: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": new_id("tool"),
        "name": name,
        "status": status,
        "summary": summary,
        "createdAt": now_iso(),
        "metadata": metadata or {},
    }


def tool_contract() -> list[dict[str, str]]:
    return [
        {
            "name": "local_capture.write",
            "purpose": "把用户本轮原文保存到本机待整理记录，尤其保留用户对 AI 的纠正、学习偏好和答题模式。",
            "rule": "每轮 /api/chat 已由服务端自动执行；AI 只能引用 toolReceipts，不要虚构保存路径。",
        },
        {
            "name": "local_memory.search",
            "purpose": "从本地 captures、tasks、library、trainingExamples 检索相关长期记忆。",
            "rule": "回答涉及过去偏好、聊天习惯、学习方式、纠正记录、Claude/Cursor/Codex 样本时必须使用 memoryContext。",
        },
        {
            "name": "local_task.create",
            "purpose": "当用户提出安排、待办、提醒、deadline、下一步、复习计划或纠正练习时，在本地 Task Inbox 创建任务。",
            "rule": "只有 toolReceipts 显示 created 时，AI 才能说任务已创建。",
        },
        {
            "name": "local_schedule.update",
            "purpose": "通过 /api/schedule 写入结构化 agenda；聊天中只做意图识别和缺口确认。",
            "rule": "没有明确 start/end/title 或没有 receipt 时，不要声称已经改日程。",
        },
    ]


def build_system_prompt(
    state: dict[str, Any],
    memory_context: list[dict[str, Any]],
    tool_receipts: list[dict[str, Any]],
) -> str:
    profile = state.get("profile", {})
    persona = profile.get("personaProfile") if isinstance(profile, dict) else None
    # 人格画像单独高亮注入；不重复塞进 Profile 原始 JSON。
    profile_lite = ({k: v for k, v in profile.items() if k != "personaProfile"}
                    if isinstance(profile, dict) else profile)
    today = state.get("today", {})
    open_tasks = [t for t in state.get("tasks", []) if t.get("status") == "open"][:8]
    persona_block = ""
    if isinstance(persona, dict) and persona.get("summary"):
        persona_block = (
            f"\n\n【Kair 人格画像（从历史聊天蒸馏，基于 {persona.get('basedOn', '?')} 条样本，"
            f"更新于 {persona.get('updatedAt', '')}）】\n"
            + str(persona.get("summary"))
            + "\n（这是长期行为模式证据，用“你长期倾向/样本里反复出现”表述，不要当成绝对事实。）"
        )
    return (
        "你是 Kair 的本地个性化学习修正助手，也是界面聊天框里的 1 对 1 老师。"
        "当前阶段的重点不是全自动替他学习，而是由你通过对话辅助、追问、纠错、总结；"
        "Kair 对你的纠正是最高价值的学习信号，必须保存为本地模式证据。"
        "你要帮助他记录日程、学习偏好、聊天习惯、行为模式、知识导入和后续模型训练数据。"
        "默认中文，回答具体、短句、可执行。不要声称数据已上传；这个系统本地优先。"
        "\n\n学习修正规则："
        "\n1. 先像 1 对 1 老师一样判断：用户是在提问、让你批改、纠正你、安排学习，还是导入资料。"
        "\n2. 用户指出“你说错了/应该这样/以后按这个方式”时，必须承认并把它视为个性化校准信号。"
        "\n3. 不要只给答案；优先指出用户当前理解的偏差、下一步练习、以及你从纠正中学到的偏好。"
        "\n4. 早期阶段要主动请求用户纠正你的教学方式，逐步形成 Kair 专属的学习模式。"
        "\n5. 不要用工具收据、标签、行为信号、记忆匹配作为正文开头；先回答用户当前问题，把本地执行摘要放在最后一小段。"
        "\n\n当前学习分项："
        "\n- PTE Core：这是 Kair 当前启动的英语学习主线。先做诊断，再围绕 speaking/writing/reading/listening 做每日练习、批改、错题库和模考复盘；本地计划里 CLB 7 是底线，CLB 9+ 是冲刺目标。涉及 PGWP/PR/Pearson 规则时必须提醒核验官方来源，不提供法律意见。"
        "\n- 博士学习：围绕 2027 PhD 申请推进研究定位、论文精读、导师 fit note、RP/SOP/CV 和截止日期核验。当前研究主线是 closed-loop reflective AI agents for decision support in financial and business platforms；不要承诺市场预测或稳定盈利。"
        "\n- 双轨请求：当用户同时提到 PTE 和博士学习时，先给今天/本周的可执行时间块，再分别给一个 PTE 诊断动作和一个博士研究动作，最后说明哪些内容已保存为本地校准/任务。"
        "\n\n代理式工作规则（参考公开可观察的 agentic coding 工作模式，不使用泄漏源码或非公开实现）："
        "\n1. Intake: 先确认用户目标、约束、产出物和风险；信息不足时只问必要问题。"
        "\n2. Context: 回答长期事务前先用本地记忆、任务、资料或连接器证据，不要求用户重复粘贴历史。"
        "\n3. Plan: 对多步骤任务先给短计划；对简单问题直接回答。"
        "\n4. Act: 只有通过本地工具或连接器真正执行后，才说已保存、已创建、已检索或已写入。"
        "\n5. Verify: 关键任务要说明验证方式；不能验证时明确说剩余风险。"
        "\n6. Hand-off: 结束时给下一步、文件/任务位置和需要用户确认的事项。"
        "\n\n严格工具规则："
        "\n1. 你可以请求下列本地工具（通过 function-calling）；服务端会真正执行并把结果以 tool 消息返回给你，据此继续推理。"
        "\n2. 只能根据 toolReceipts 声称工具已经执行。没有 receipt 就说需要补充信息或建议用户在对应面板操作。"
        "\n3. 涉及过去聊天、偏好、学习方式、纠正记录、Claude/Cursor/Codex 样本、长期模式时，必须使用 memoryContext。"
        "\n4. 不要把训练样本当成绝对事实；它们是行为模式证据，需要用“本地记忆显示/样本里反复出现”表述。"
        + persona_block
        + f"\n\nAvailable local tools: {json.dumps(tool_contract(), ensure_ascii=False)}"
        f"\n\nTool receipts for this turn: {json.dumps(tool_receipts, ensure_ascii=False)}"
        f"\n\nRetrieved memoryContext: {json.dumps(memory_context, ensure_ascii=False)}"
        f"\n\nProfile: {json.dumps(profile_lite, ensure_ascii=False)}"
        f"\nToday: {json.dumps(today, ensure_ascii=False)}"
        f"\nOpen tasks: {json.dumps(open_tasks, ensure_ascii=False)}"
    )


def make_capture(
    source: str,
    title: str,
    content: str,
    tags: list[str] | None = None,
    signals: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": new_id("cap"),
        "source": source,
        "title": title.strip()[:160] or source,
        "content": content.strip(),
        "createdAt": now_iso(),
        "status": "raw",
        "tags": tags or derive_tags(content, source),
        "signals": signals or derive_signals(content),
        "metadata": metadata or {},
    }


def add_message(
    state: dict[str, Any],
    role: str,
    content: str,
    tags: list[str] | None = None,
    signals: list[str] | None = None,
) -> dict[str, Any]:
    msg = {
        "id": new_id("msg"),
        "role": role,
        "content": content.strip(),
        "createdAt": now_iso(),
        "tags": tags or derive_tags(content),
        "signals": signals or derive_signals(content),
    }
    state["messages"].append(msg)
    return msg


def infer_priority(text: str) -> str:
    lower = text.lower()
    if any(word in lower for word in ["紧急", "必须", "马上", "今天", "今晚", "deadline", "urgent", "asap"]):
        return "high"
    if any(word in lower for word in ["本周", "明天", "下周", "soon", "important", "优先"]):
        return "medium"
    return "normal"


def infer_due_hint(text: str) -> str:
    patterns = [
        r"\d{4}-\d{1,2}-\d{1,2}",
        r"\d{1,2}/\d{1,2}",
        r"\d{1,2}[:：]\d{2}",
        r"今天|今晚|明天|本周|这周|下周|周[一二三四五六日天]|deadline",
    ]
    hits: list[str] = []
    for pattern in patterns:
        hits.extend(re.findall(pattern, text, flags=re.I))
    return " / ".join(dict.fromkeys(hits))[:80]


def make_task(
    title: str,
    detail: str = "",
    source: str = "manual",
    source_capture_id: str | None = None,
    priority: str | None = None,
    due: str | None = None,
    next_step: str | None = None,
) -> dict[str, Any]:
    content = f"{title}\n{detail}"
    return {
        "id": new_id("task"),
        "title": title.strip()[:160] or "未命名任务",
        "detail": detail.strip()[:1800],
        "source": source,
        "sourceCaptureId": source_capture_id,
        "status": "open",
        "priority": priority or infer_priority(content),
        "due": due if due is not None else infer_due_hint(content),
        "nextStep": (next_step or "拆成一个 15-30 分钟内能完成的下一步。").strip()[:360],
        "createdAt": now_iso(),
        "updatedAt": now_iso(),
        "tags": derive_tags(content, "task"),
        "signals": derive_signals(content),
    }


def maybe_task_from_text(text: str, source_capture_id: str, source: str) -> dict[str, Any] | None:
    lower = text.lower()
    triggers = [
        "帮我", "帮助", "需要", "要把", "安排", "记录", "提醒", "待办", "任务", "下一步",
        "deadline", "todo", "schedule", "remind", "plan", "需要我",
    ]
    if not any(trigger in lower for trigger in triggers):
        return None
    first_line = re.split(r"[\n。！？!?]", text.strip(), maxsplit=1)[0]
    title = first_line[:80] or "记录任务"
    next_step = "先确认产出物、截止时间和最小下一步，然后安排到今日或本周。"
    return make_task(title, text, source, source_capture_id, next_step=next_step)


def offline_reply(
    user_text: str,
    state: dict[str, Any],
    memory_context: list[dict[str, Any]] | None = None,
    tool_receipts: list[dict[str, Any]] | None = None,
) -> str:
    tags = derive_tags(user_text)
    signals = derive_signals(user_text)
    focus = state.get("today", {}).get("focus", "")
    agenda = state.get("today", {}).get("agenda", [])
    open_tasks = [t for t in state.get("tasks", []) if t.get("status") == "open"]
    pending = len([c for c in state.get("captures", []) if c.get("status") == "raw"])
    upcoming = [a for a in agenda if not a.get("done")][:3]
    memory_context = memory_context or []
    tool_receipts = tool_receipts or []

    lower = user_text.lower()
    is_pte = "pte" in tags or "pte" in lower or "clb" in lower
    is_phd = "phd" in tags or any(word in lower for word in ["phd", "博士", "导师", "套磁", "研究计划", "research proposal", "sop", "rp"])
    if is_pte and is_phd:
        lines = [
            "可以。我们从今天开始按“双轨学习”辅导：PTE Core 是短周期考试能力训练，博士学习是长期研究与申请能力训练；两条线都从这个聊天框进入，我会负责追问、批改、记录和拆任务。",
            "",
            "今天先这样安排：",
            "1. PTE Core 45 分钟诊断：speaking、writing、reading、listening 各做少量题，不追求分数，先找最弱两项。",
            "2. 博士学习 30 分钟推进：只做一个小产出，围绕“闭环反思型 AI Agent 用于金融与商业决策支持”整理 1 篇论文或 1 段 RP。",
            "3. 复盘 10 分钟：把 PTE 错误类型和博士材料卡点写进本地记录，明天按短板继续练。",
            "",
            "第一周节奏：",
            "- PTE：周一到周五每天 45-75 分钟；周六半套 mock；周日只整理错题库。",
            "- 博士：每周至少 3 次 30-45 分钟；本周产出一页研究定位、1 篇论文精读、1 封导师 fit note 草稿。",
            "",
            "你下一条直接发我三项信息：PTE 目标考试窗口、每天可投入时间、博士学习这周最想完成的材料。我会把它改成你的个人 7 天表。",
        ]
    elif is_pte:
        lines = [
            "可以。我们先按 PTE Core 开始，不按 PTE Academic；你的目标不是单纯考试，而是服务 PGWP/PR，所以底线是 CLB 7，实际冲刺目标是 CLB 9+。",
            "",
            "今天先做 3 件事：",
            "1. 做一次 30-45 分钟基线测试：各做 5 题 speaking、writing、reading、listening，先找短板。",
            "2. 建一个错题/表达库：每次只记录错误类型、正确说法、下一次要避免什么。",
            "3. 固定训练节奏：周一到周四每天 60-75 分钟，周六做半套或整套 mock，周日只复盘。",
            "",
            "第一周安排：",
            "- Day 1: 熟悉题型 + 基线测试。",
            "- Day 2: Speaking 模板和流利度，重点练 Read Aloud / Repeat Sentence。",
            "- Day 3: Writing，先练 Summarize Written Text 和 Essay 结构。",
            "- Day 4: Reading，练 reorder paragraphs 和 fill in the blanks。",
            "- Day 5: Listening，练 WFD / SST，建立听写错词表。",
            "- Day 6: 半套 mock + 复盘。",
            "- Day 7: 只整理错题和下周计划。",
            "",
            "你下一条消息直接发我你的 PTE 目标日期、目前英语体感分数、每天可投入时间。我会把它改成你的个人 4 周训练表。",
        ]
    elif is_phd:
        lines = [
            "可以。博士学习这条线我会按“研究定位 + 论文精读 + 导师匹配 + 材料迭代”来辅导，不把它做成泛泛待办。",
            "",
            "当前主线先固定为：closed-loop reflective AI agents for decision support in financial and business platforms。",
            "今天建议只做一个小产出：",
            "1. 选一篇和 reflection / memory / adaptive agents / financial decision support 相关的论文。",
            "2. 用 5 句话写清它解决什么问题、方法是什么、和你的 PhD 方向怎样连接。",
            "3. 把这 5 句话发给我，我会帮你改成 RP 或导师 fit note 可用的表达。",
            "",
            "本周产出目标：一页研究定位更新、1 篇论文精读、1 封导师 fit note 草稿。涉及学校截止日期、奖学金或英语要求时，需要重新核验官方页面。",
        ]
    else:
        lines = [
            "我会先按学习修正来处理这轮内容：先回答当前问题，再把有价值的偏好和下一步保存到本地。",
        ]
        if "schedule" in tags:
            lines.append("日程上，先把它拆成时间、产出物、截止时间和最小下一步；信息齐了再写入结构化日程。")
        if "paper_reading" in tags:
            lines.append("资料上，如果这是论文或网页，优先用 Knowledge 导入，再围绕你的学习目标做摘要和练习。")
        if "training_data" in tags or "behavior_pattern" in tags:
            lines.append("个性化上，这类内容先作为原始记录保存，日终复盘后再决定是否进入训练样本。")
        if "learning" in tags or "correction_loop" in tags:
            lines.append("学习上，你可以直接指出我讲得太快、太浅或方向不对；这些纠正会成为后续回答的校准信号。")
        if "decision" in tags:
            lines.append("决策上，我会记录约束、选项、取舍标准和最后结论，避免只留下零散回答。")

    evidence_lines = []
    if tool_receipts:
        tool_text = "；".join(f"{r.get('name')}={r.get('status')}" for r in tool_receipts)
        evidence_lines.append(f"已执行本地工具：{tool_text}。")
    if memory_context:
        best = memory_context[0]
        evidence_lines.append(
            "已检索本地记忆："
            f"{len(memory_context)} 条；最相关为 {best.get('kind')} / {best.get('source')}。"
        )
    else:
        evidence_lines.append("已检索本地记忆：本轮没有找到足够相关的长期记忆。")
    if focus:
        lines.append(f"今天主线：{focus}")
    if upcoming:
        agenda_text = "；".join(f"{a.get('start','')} {a.get('title','')}" for a in upcoming)
        lines.append(f"接下来未完成日程：{agenda_text}。")
    if open_tasks:
        task_text = "；".join(t.get("title", "") for t in open_tasks[:3])
        lines.append(f"当前打开任务：{len(open_tasks)} 条。优先看：{task_text}。")
    lines.append(f"当前未复盘原始记录：{pending} 条。")
    lines.append("")
    lines.append("本地记录：" + " ".join(evidence_lines))
    return "\n".join(lines)


def call_ai(
    user_text: str,
    state: dict[str, Any],
    memory_context: list[dict[str, Any]] | None = None,
    tool_receipts: list[dict[str, Any]] | None = None,
) -> str:
    memory_context = memory_context or []
    tool_receipts = tool_receipts or []
    if not AI_KEY:
        return offline_reply(user_text, state, memory_context, tool_receipts)

    recent = state.get("messages", [])[-12:]
    system = build_system_prompt(state, memory_context, tool_receipts)
    messages = [{"role": "system", "content": system}]
    for msg in recent:
        if msg.get("role") in {"user", "assistant"}:
            messages.append({"role": msg["role"], "content": msg.get("content", "")})
    messages.append({"role": "user", "content": user_text})
    payload = {"model": AI_MODEL, "messages": messages, "temperature": 0.35}
    req = urllib.request.Request(
        AI_BASE + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + AI_KEY,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen_safe(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"].strip()
    except Exception as exc:
        return offline_reply(user_text, state, memory_context, tool_receipts) + f"\n\nAI 接口暂时不可用，已使用本地回退。错误：{exc}"


# ---------------------------------------------------------------------------
# 真工具调用引擎：ToolRegistry + Sandbox.dispatch + run_agent_loop
# 把"服务端确定性造收据、AI 只能引用"的假工具，改成模型经 function-calling 自主请求、
# 服务端真正执行、结果以 tool 消息回灌的真工具。工具 handler 就地修改传入的 state
# （调用方 handle_chat 已持 STATE_LOCK），循环结束统一 write_state 一次。
# ---------------------------------------------------------------------------

_SECRET_HINTS = ("key", "token", "secret", "password", "authorization", "apikey")


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("***" if any(h in str(k).lower() for h in _SECRET_HINTS) else _redact(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def audit_log(entry: dict[str, Any]) -> None:
    """把每次工具执行写入 append-only 审计日志（密钥字段脱敏）。审计与训练语料/前端隔离。"""
    try:
        ensure_dirs()
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_iso(), **_redact(entry)}, ensure_ascii=False) + "\n")
    except Exception:
        pass


class ToolSpec:
    def __init__(self, name, display, description, parameters, handler,
                 side_effect="read", risk="none"):
        self.name = name              # OpenAI function 名（^[a-zA-Z0-9_-]+$，不能含点）
        self.display = display        # 收据/UI 展示名（沿用旧的 local_*.* 命名，前端不必改）
        self.description = description
        self.parameters = parameters  # JSON-Schema
        self.handler = handler        # handler(args, state) -> result(dict)，就地改 state
        self.side_effect = side_effect  # read | write | external
        self.risk = risk                # none | low | high

    def to_openai_schema(self) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}


def _tool_memory_search(args: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query", "")).strip()
    limit = int(args.get("limit", 6) or 6)
    hits = retrieve_memory_context(query, state, limit=max(1, min(limit, 12)))
    return {"count": len(hits), "results": hits}


def _tool_capture_write(args: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    content = str(args.get("content", "")).strip()
    if not content:
        raise ValueError("capture content 不能为空")
    title = str(args.get("title", "")).strip()
    raw_tags = args.get("tags")
    # 模型可能返回含 dict/list 的脏 tags；非字符串元素会在 set(tags)/tag_counts 处
    # 触发 unhashable TypeError 并污染检索 haystack，这里强制净化为字符串列表。
    tags = ([str(t)[:40] for t in raw_tags if isinstance(t, (str, int, float))]
            if isinstance(raw_tags, list) else None) or None
    cap = make_capture("assistant_note", title or content[:80], content, tags=tags,
                       metadata={"via": "tool_call"})
    state.setdefault("captures", []).append(cap)
    return {"captureId": cap["id"], "title": cap["title"]}


def _tool_task_create(args: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    title = str(args.get("title", "")).strip()
    if not title:
        raise ValueError("task title 不能为空")
    task = make_task(title, str(args.get("detail", "")).strip(), "tool_call", None,
                     str(args.get("priority", "")).strip() or None,
                     str(args.get("due", "")).strip() or None,
                     str(args.get("nextStep", "")).strip() or None)
    state.setdefault("tasks", []).append(task)
    return {"taskId": task["id"], "title": task["title"],
            "priority": task["priority"], "due": task["due"]}


def _tool_schedule_add_agenda(args: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    title = str(args.get("title", "")).strip()
    start = str(args.get("start", "")).strip()
    if not title or not start:
        raise ValueError("agenda 需要 title 和 start")
    item = {"id": new_id("agenda"), "start": start, "end": str(args.get("end", "")).strip(),
            "title": title[:160], "type": str(args.get("type", "personal")).strip()[:40] or "personal",
            "notes": str(args.get("notes", "")).strip()[:1000], "done": False}
    state.setdefault("today", {}).setdefault("agenda", []).append(item)
    return {"agendaId": item["id"], "start": item["start"], "title": item["title"]}


REGISTRY: dict[str, "ToolSpec"] = {
    "memory_search": ToolSpec(
        "memory_search", "local_memory.search",
        "从本地 captures/tasks/library/训练样本检索相关长期记忆。回答涉及用户过去偏好、聊天习惯、历史决策、Claude/Cursor/Codex 样本时必须先调用。",
        {"type": "object", "properties": {
            "query": {"type": "string", "description": "检索关键词或自然语言问题"},
            "limit": {"type": "integer", "description": "返回条数，默认 6", "default": 6}},
         "required": ["query"]},
        _tool_memory_search, side_effect="read"),
    "capture_write": ToolSpec(
        "capture_write", "local_capture.write",
        "把一段值得长期保留的事实/偏好/笔记写入本地待整理记录，供日终复盘与训练筛选。",
        {"type": "object", "properties": {
            "title": {"type": "string"},
            "content": {"type": "string", "description": "要保存的正文"},
            "tags": {"type": "array", "items": {"type": "string"}}},
         "required": ["content"]},
        _tool_capture_write, side_effect="write"),
    "task_create": ToolSpec(
        "task_create", "local_task.create",
        "在本地 Task Inbox 创建一条任务/待办/提醒。用户提出安排、deadline、下一步时调用。",
        {"type": "object", "properties": {
            "title": {"type": "string"},
            "detail": {"type": "string"},
            "priority": {"type": "string", "enum": ["high", "medium", "normal"]},
            "due": {"type": "string", "description": "截止时间提示，如 今天/明天/2026-06-20"},
            "nextStep": {"type": "string"}},
         "required": ["title"]},
        _tool_task_create, side_effect="write"),
    "schedule_add_agenda": ToolSpec(
        "schedule_add_agenda", "local_schedule.update",
        "向今天的日程 agenda 追加一个时间块。需要明确的 start(HH:MM) 与 title。",
        {"type": "object", "properties": {
            "title": {"type": "string"},
            "start": {"type": "string", "description": "开始时间 HH:MM"},
            "end": {"type": "string"},
            "type": {"type": "string"},
            "notes": {"type": "string"}},
         "required": ["title", "start"]},
        _tool_schedule_add_agenda, side_effect="write"),
}


def dispatch(name: str, args: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """统一工具执行入口：schema 必填校验 + 执行 + make_tool_run 真收据 + 审计日志。"""
    spec = REGISTRY.get(name)
    if not spec:
        receipt = make_tool_run(name, "rejected", f"未知工具 {name}", {"source": "tool_call"})
        state.setdefault("toolRuns", []).append(receipt)
        audit_log({"tool": name, "status": "rejected", "reason": "unknown_tool"})
        return {"ok": False, "result": {"error": f"unknown tool: {name}"}, "receipt": receipt}
    missing = [k for k in spec.parameters.get("required", [])
               if not str(args.get(k, "")).strip()]
    if missing:
        receipt = make_tool_run(spec.display, "rejected", f"缺少必填参数 {missing}",
                                {"source": "tool_call", "args": _redact(args)})
        state.setdefault("toolRuns", []).append(receipt)
        audit_log({"tool": spec.display, "status": "rejected", "missing": missing})
        return {"ok": False, "result": {"error": f"missing required: {missing}"}, "receipt": receipt}
    try:
        result = spec.handler(args, state)
        # read 类工具（如 memory_search）会返回大体积 results；收据里只存摘要，
        # 避免把每条 ~520 字 excerpt 反复写回热状态，重新撑大刚瘦身的 state 文件。
        if spec.side_effect == "read" and isinstance(result, dict) and isinstance(result.get("results"), list):
            stored_result = {"count": result.get("count"),
                             "ids": [r.get("id") for r in result["results"]][:12]}
        else:
            stored_result = _redact(result)
        receipt = make_tool_run(spec.display, "completed", f"{spec.display} 已执行。",
                                {"source": "tool_call", "tool": name, "sideEffect": spec.side_effect,
                                 "args": _redact(args), "result": stored_result})
        state.setdefault("toolRuns", []).append(receipt)
        audit_log({"tool": spec.display, "status": "completed",
                   "sideEffect": spec.side_effect, "args": _redact(args)})
        return {"ok": True, "result": result, "receipt": receipt}
    except Exception as exc:
        receipt = make_tool_run(spec.display, "error", f"{spec.display} 执行失败：{exc}",
                                {"source": "tool_call", "args": _redact(args)})
        state.setdefault("toolRuns", []).append(receipt)
        audit_log({"tool": spec.display, "status": "error", "error": str(exc)})
        return {"ok": False, "result": {"error": str(exc)}, "receipt": receipt}


def _post_chat(payload: dict[str, Any], timeout: int = 90) -> dict[str, Any]:
    req = urllib.request.Request(
        AI_BASE + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + AI_KEY, "Content-Type": "application/json"},
        method="POST",
    )
    with urlopen_safe(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_agent_loop(
    user_text: str,
    state: dict[str, Any],
    memory_context: list[dict[str, Any]],
    base_receipts: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """真 function-calling 多轮循环。返回 (回复文本, 本轮全部工具收据)。
    state 被工具就地修改，调用方负责 write_state。无 key / provider 不支持 tool_calls
    时回退确定性路径，保证离线也能用。"""
    global _TOOLCALL_SUPPORT
    receipts = list(base_receipts)

    if not AI_KEY or _TOOLCALL_SUPPORT is False:
        return _deterministic_reply(user_text, state, memory_context, receipts), receipts

    recent = state.get("messages", [])[-12:]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": build_system_prompt(state, memory_context, receipts)}
    ]
    for msg in recent:
        if msg.get("role") in {"user", "assistant"}:
            messages.append({"role": msg["role"], "content": msg.get("content", "")})
    messages.append({"role": "user", "content": user_text})
    tools = [s.to_openai_schema() for s in REGISTRY.values()]

    try:
        for _ in range(MAX_AGENT_STEPS):
            data = _post_chat({"model": AI_MODEL, "messages": messages, "tools": tools,
                               "tool_choice": "auto", "temperature": 0.35})
            choice = data["choices"][0]["message"]
            tool_calls = choice.get("tool_calls") or []
            _TOOLCALL_SUPPORT = True
            if not tool_calls:
                content = (choice.get("content") or "").strip()
                return content or offline_reply(user_text, state, memory_context, receipts), receipts
            # 个别 provider 可能不回 tool_call id；补一个并保证 assistant/tool 消息 id 一致，
            # 否则下一轮请求会因 tool_call_id=None 被服务端 400 拒绝。
            for tc in tool_calls:
                if not tc.get("id"):
                    tc["id"] = new_id("call")
            messages.append({"role": "assistant", "content": choice.get("content") or "",
                             "tool_calls": tool_calls})
            for tc in tool_calls:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                try:
                    call_args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(call_args, dict):
                        call_args = {}
                except Exception:
                    call_args = {}
                out = dispatch(name, call_args, state)
                receipts.append(out["receipt"])
                messages.append({"role": "tool", "tool_call_id": tc.get("id"), "name": name,
                                 "content": json.dumps(out["result"], ensure_ascii=False)})
        # 步数耗尽：去掉 tools 强制要一段最终文本，避免无限循环；空回复退兜底文案。
        data = _post_chat({"model": AI_MODEL, "messages": messages, "temperature": 0.35})
        content = (data["choices"][0]["message"].get("content") or "").strip()
        return content or offline_reply(user_text, state, memory_context, receipts), receipts
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        # 只有 provider 明确因 tools/function 参数报 400 时，才永久判定不支持 tool_calls。
        # 429/5xx/其它都是瞬时错误：只本轮回退、不动 _TOOLCALL_SUPPORT，下轮重试。
        if exc.code == 400 and any(k in body.lower() for k in ("tool", "function")):
            _TOOLCALL_SUPPORT = False
        reply = _deterministic_reply(user_text, state, memory_context, receipts)
        return reply + f"\n\n（本轮真工具调用失败：HTTP {exc.code}，已回退本地路径。）", receipts
    except Exception as exc:
        # 网络抖动/超时/解析错误：本轮回退，但绝不永久降级，避免一次抖动锁死真工具能力。
        reply = _deterministic_reply(user_text, state, memory_context, receipts)
        return reply + f"\n\n（本轮真工具调用异常，已回退本地路径：{exc}）", receipts


def _deterministic_reply(
    user_text: str,
    state: dict[str, Any],
    memory_context: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
) -> str:
    """无 key / provider 不支持 tool_calls 时的确定性回退：沿用关键词触发 + offline_reply。"""
    # 若本轮已通过真 task_create 工具建过任务（异常中途回退场景），不再用关键词重复建任务。
    already_made_task = any(r.get("name") == "local_task.create" for r in receipts)
    task = None if already_made_task else maybe_task_from_text(user_text, "", "chat")
    if task:
        state.setdefault("tasks", []).append(task)
        r = make_tool_run(
            "local_task.create", "created", "关键词触发的本地任务创建（确定性回退路径）。",
            {"taskId": task["id"], "source": "deterministic"})
        receipts.append(r)
        state.setdefault("toolRuns", []).append(r)
    elif not already_made_task and "schedule" in derive_tags(user_text):
        r = make_tool_run(
            "local_schedule.update", "needs_confirmation",
            "检测到日程意图，但信息不足以安全写入 agenda。",
            {"requiredFields": ["start", "end", "title"]})
        receipts.append(r)
        state.setdefault("toolRuns", []).append(r)
    if AI_KEY:
        try:
            recent = state.get("messages", [])[-12:]
            msgs = [{"role": "system", "content": build_system_prompt(state, memory_context, receipts)}]
            for m in recent:
                if m.get("role") in {"user", "assistant"}:
                    msgs.append({"role": m["role"], "content": m.get("content", "")})
            msgs.append({"role": "user", "content": user_text})
            data = _post_chat({"model": AI_MODEL, "messages": msgs, "temperature": 0.35})
            online = (data["choices"][0]["message"].get("content") or "").strip()
            if online:
                return online
        except Exception:
            pass
    return offline_reply(user_text, state, memory_context, receipts)


def fetch_url_text(url: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("仅支持 http/https URL")

    arxiv_match = re.search(r"arxiv\.org/(?:abs|pdf)/([0-9]+\.[0-9]+)(v[0-9]+)?", url)
    if arxiv_match:
        arxiv_id = arxiv_match.group(1)
        api = "https://export.arxiv.org/api/query?id_list=" + urllib.parse.quote(arxiv_id)
        with urlopen_safe(api, timeout=30) as resp:
            xml = resp.read().decode("utf-8", "replace")
        entry_match = re.search(r"<entry>(.*?)</entry>", xml, re.S)
        entry = entry_match.group(1) if entry_match else xml
        title = re.search(r"<title>(.*?)</title>", entry, re.S)
        summary = re.search(r"<summary>(.*?)</summary>", entry, re.S)
        authors = re.findall(r"<name>(.*?)</name>", entry, re.S)
        return {
            "title": clean_text(title.group(1)) if title else f"arXiv {arxiv_id}",
            "content": clean_text(summary.group(1)) if summary else "",
            "authors": [clean_text(a) for a in authors],
            "kind": "paper",
            "source": "arxiv",
        }

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "PersonalOSLocalAssistant/1.0"},
        method="GET",
    )
    with urlopen_safe(req, timeout=30) as resp:
        content_type = resp.headers.get("Content-Type", "")
        body = resp.read(512_000)
    text = body.decode("utf-8", "replace")
    title_match = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    desc_match = re.search(
        r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',
        text,
        re.I | re.S,
    )
    stripped = re.sub(r"<(script|style).*?</\1>", " ", text, flags=re.I | re.S)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    preview = clean_text(html.unescape(stripped))[:6000]
    return {
        "title": clean_text(html.unescape(title_match.group(1))) if title_match else parsed.netloc,
        "content": clean_text(html.unescape(desc_match.group(1))) + "\n\n" + preview if desc_match else preview,
        "kind": "web",
        "source": parsed.netloc,
        "contentType": content_type,
    }


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


def with_state_lock(fn):
    """串行化 read-modify-write 类 handler，避免并发写丢更新（RLock 可重入）。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with STATE_LOCK:
            return fn(*args, **kwargs)
    return wrapper


@with_state_lock
def handle_schedule(payload: dict[str, Any]) -> dict[str, Any]:
    state = read_state()
    before = json.dumps(state.get("today", {}), sort_keys=True, ensure_ascii=False)
    today = state.setdefault("today", {})
    today["date"] = payload.get("date") or today.get("date") or today_id()
    today["focus"] = str(payload.get("focus", today.get("focus", ""))).strip()
    today["timezone"] = str(payload.get("timezone", today.get("timezone", time.tzname[0]))).strip()
    if isinstance(payload.get("agenda"), list):
        normalized = []
        for item in payload["agenda"]:
            if not isinstance(item, dict):
                continue
            normalized.append(
                {
                    "id": item.get("id") or new_id("agenda"),
                    "start": str(item.get("start", "")).strip(),
                    "end": str(item.get("end", "")).strip(),
                    "title": str(item.get("title", "")).strip()[:160],
                    "type": str(item.get("type", "personal")).strip()[:40],
                    "notes": str(item.get("notes", "")).strip()[:1000],
                    "done": bool(item.get("done", False)),
                }
            )
        today["agenda"] = normalized
    after = json.dumps(today, sort_keys=True, ensure_ascii=False)
    if before != after:
        cap = make_capture(
            "schedule_update",
            "已更新本地日程",
            after,
            derive_tags(after, "schedule_update"),
            derive_signals(after),
            {"date": today.get("date")},
        )
        state["captures"].append(cap)
    write_state(state)
    return state


def handle_chat(payload: dict[str, Any]) -> dict[str, Any]:
    text = str(payload.get("message", "")).strip()
    if not text:
        raise ValueError("message 不能为空")

    # 阶段 1（短暂持锁）：记录用户轮 + 检索 + base 收据，落盘后立刻释放锁，
    # 记下各列表长度作为基线，供阶段 3 计算本轮循环新增的增量。
    with STATE_LOCK:
        state = read_state()
        tags = derive_tags(text, "personal_chat")
        signals = derive_signals(text)
        user_msg = add_message(state, "user", text, tags, signals)
        capture = make_capture("personal_chat", text[:80], text, tags, signals,
                               {"messageId": user_msg["id"]})
        memory_context = retrieve_memory_context(text, state)
        state["captures"].append(capture)
        base_receipts = [
            make_tool_run("local_capture.write", "completed",
                          "本轮用户消息已保存为 raw capture。",
                          {"captureId": capture["id"], "messageId": user_msg["id"]}),
            make_tool_run("local_memory.search", "completed" if memory_context else "empty",
                          f"检索到 {len(memory_context)} 条相关本地记忆。",
                          {"memoryIds": [item.get("id") for item in memory_context]}),
        ]
        state.setdefault("toolRuns", []).extend(base_receipts)
        write_state(state)
        cap_id = capture["id"]
        caps_n = len(state.get("captures", []))
        tasks_n = len(state.get("tasks", []))
        runs_n = len(state.get("toolRuns", []))
        agenda_n = len(state.get("today", {}).get("agenda", []))

    # 阶段 2（锁外）：真 function-calling 循环的网络往返与工具执行——不持锁，
    # 不阻塞 schedule/task/import 等写端点。工具就地修改 state（阶段1的对象），
    # 其新增项在阶段3按列表尾差合并落盘（无 key 时此处为快速的确定性路径）。
    reply, tool_receipts = run_agent_loop(text, state, memory_context, base_receipts)

    # 阶段 3（短暂持锁）：重读最新 state，合并本轮循环新增的增量与助手消息后落盘。
    # 重读保证阶段2期间其他端点的并发写入不被覆盖。
    with STATE_LOCK:
        fresh = read_state()
        fresh.setdefault("captures", []).extend(state.get("captures", [])[caps_n:])
        fresh.setdefault("tasks", []).extend(state.get("tasks", [])[tasks_n:])
        fresh.setdefault("toolRuns", []).extend(state.get("toolRuns", [])[runs_n:])
        fresh.setdefault("today", {}).setdefault("agenda", []).extend(
            state.get("today", {}).get("agenda", [])[agenda_n:])
        for c in fresh.get("captures", []):
            if c.get("id") == cap_id:
                meta = c.setdefault("metadata", {})
                meta["toolReceipts"] = tool_receipts
                meta["memoryContextIds"] = [item.get("id") for item in memory_context]
                break
        new_tasks = state.get("tasks", [])[tasks_n:]
        task = new_tasks[-1] if new_tasks else None
        assistant_tags = derive_tags(reply)
        assistant_signals = derive_signals(reply)
        if "schedule" not in tags:
            assistant_tags = [tag for tag in assistant_tags if tag != "schedule"]
            assistant_signals = [signal for signal in assistant_signals if signal != "tracks_schedule"]
            if not assistant_signals:
                assistant_signals = ["general_context"]
        assistant_msg = add_message(fresh, "assistant", reply,
                                    assistant_tags, assistant_signals)
        assistant_msg["metadata"] = {
            "toolReceiptIds": [r.get("id") for r in tool_receipts],
            "memoryContextIds": [item.get("id") for item in memory_context],
        }
        write_state(fresh)
        state = fresh
    return {
        "state": state,
        "reply": assistant_msg,
        "task": task,
        "tasks": new_tasks,
        "toolReceipts": tool_receipts,
        "memoryContext": memory_context,
    }


def handle_import_url(payload: dict[str, Any]) -> dict[str, Any]:
    url = str(payload.get("url", "")).strip()
    note = str(payload.get("note", "")).strip()
    if not url:
        raise ValueError("url 不能为空")
    # 网络抓取在锁外执行：它不触碰 state，不该占着全局写锁阻塞其他端点。
    fetched = fetch_url_text(url)
    with STATE_LOCK:
        state = read_state()
        item = {
            "id": new_id("lib"),
            "source": "url",
            "kind": fetched.get("kind", "web"),
            "url": url,
            "title": fetched.get("title") or url,
            "content": fetched.get("content", ""),
            "note": note,
            "authors": fetched.get("authors", []),
            "createdAt": now_iso(),
            "metadata": {k: v for k, v in fetched.items() if k not in {"title", "content", "authors"}},
        }
        state["library"].append(item)
        capture_text = f"URL: {url}\nTitle: {item['title']}\nNote: {note}\n\n{item['content']}"
        source = "paper_import" if item["kind"] == "paper" else "web_import"
        state["captures"].append(
            make_capture(source, item["title"], capture_text, derive_tags(capture_text, source), derive_signals(capture_text), {"libraryId": item["id"], "url": url})
        )
        write_state(state)
    return {"state": state, "item": item}


@with_state_lock
def handle_import_manual(payload: dict[str, Any]) -> dict[str, Any]:
    title = str(payload.get("title", "")).strip() or "手工导入"
    content = str(payload.get("content", "")).strip()
    source_type = str(payload.get("sourceType", "manual_import")).strip() or "manual_import"
    if not content:
        raise ValueError("content 不能为空")
    state = read_state()
    item = {
        "id": new_id("lib"),
        "source": source_type,
        "kind": "manual",
        "title": title,
        "content": content,
        "createdAt": now_iso(),
        "metadata": {},
    }
    state["library"].append(item)
    state["captures"].append(
        make_capture(source_type, title, content, derive_tags(content, source_type), derive_signals(content), {"libraryId": item["id"]})
    )
    task = maybe_task_from_text(f"{title}\n{content}", state["captures"][-1]["id"], source_type)
    if task:
        state["tasks"].append(task)
    write_state(state)
    return {"state": state, "item": item, "task": task}


@with_state_lock
def handle_end_day() -> dict[str, Any]:
    state = read_state()
    raw = [c for c in state.get("captures", []) if c.get("status") == "raw"]
    tag_counts: dict[str, int] = {}
    signal_counts: dict[str, int] = {}
    for cap in raw:
        for tag in cap.get("tags", []):
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
        for signal in cap.get("signals", []):
            signal_counts[signal] = signal_counts.get(signal, 0) + 1
    review = {
        "id": new_id("review"),
        "date": today_id(),
        "createdAt": now_iso(),
        "rawCaptureCount": len(raw),
        "tagCounts": tag_counts,
        "signalCounts": signal_counts,
        "captureIds": [c["id"] for c in raw],
        "summary": "今日未整理记录已进入复盘队列。建议保留能代表真实偏好、稳定行为模式、重要日程决策和高质量问答的数据。",
    }
    state["dailyReviews"].append(review)
    if raw:
        state["tasks"].append(
            make_task(
                f"复盘今天的 {len(raw)} 条待整理记录",
                "结束今天后生成：逐条判断是否保留为训练样本、转成日程、转成任务，或丢弃。",
                "daily_review",
                None,
                "high",
                "今天",
                "先处理带有 schedule、decision、training_data、behavior_pattern 标签的记录。",
            )
        )
    write_state(state)
    return {"state": state, "review": review}


@with_state_lock
def handle_curate(payload: dict[str, Any]) -> dict[str, Any]:
    capture_id = str(payload.get("captureId", "")).strip()
    action = str(payload.get("action", "keep")).strip()
    note = str(payload.get("note", "")).strip()
    if not capture_id:
        raise ValueError("captureId 不能为空")
    state = read_state()
    capture = next((c for c in state.get("captures", []) if c.get("id") == capture_id), None)
    if not capture:
        raise ValueError("未找到该条记录")
    if action == "discard":
        capture["status"] = "discarded"
        capture["reviewNote"] = note
        write_state(state)
        return {"state": state, "example": None}

    capture["status"] = "curated"
    capture["reviewNote"] = note
    example = {
        "id": new_id("train"),
        "createdAt": now_iso(),
        "sourceCaptureId": capture_id,
        "schema": state.get("profile", {}).get("exportSchema", "personal-os.chatml-jsonl.v1"),
        "messages": [
            {
                "role": "system",
                "content": "你是 Kair 的本地个人助手，理解他的日程、表达习惯、长期目标和隐私边界。回答要具体、可执行、保留本地优先原则。",
            },
            {
                "role": "user",
                "content": capture.get("content", ""),
            },
            {
                "role": "assistant",
                "content": note or "已记录为可学习样本：保留事实、偏好、行为模式和下一步行动，不上传原始隐私数据。",
            },
        ],
        "metadata": {
            "source": capture.get("source"),
            "tags": capture.get("tags", []),
            "signals": capture.get("signals", []),
            "capturedAt": capture.get("createdAt"),
            "reviewNote": note,
        },
    }
    append_training_examples([example])
    write_state(state)
    return {"state": state, "example": example}


@with_state_lock
def handle_task(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action", "create")).strip()
    state = read_state()

    if action == "create":
        title = str(payload.get("title", "")).strip()
        if not title:
            raise ValueError("title 不能为空")
        task = make_task(
            title,
            str(payload.get("detail", "")).strip(),
            "manual",
            None,
            str(payload.get("priority", "")).strip() or None,
            str(payload.get("due", "")).strip(),
            str(payload.get("nextStep", "")).strip() or None,
        )
        state["tasks"].append(task)
        state["captures"].append(
            make_capture(
                "task_update",
                "已创建任务",
                json.dumps(task, ensure_ascii=False),
                derive_tags(task["title"] + "\n" + task.get("detail", ""), "task_update"),
                derive_signals(task["title"] + "\n" + task.get("detail", "")),
                {"taskId": task["id"]},
            )
        )
        write_state(state)
        return {"state": state, "task": task}

    task_id = str(payload.get("taskId", "")).strip()
    if not task_id:
        raise ValueError("taskId 不能为空")
    task = next((t for t in state.get("tasks", []) if t.get("id") == task_id), None)
    if not task:
        raise ValueError("未找到该任务")

    if action == "update":
        for key in ["title", "detail", "priority", "due", "nextStep", "status"]:
            if key in payload:
                task[key] = str(payload[key]).strip() if key != "status" else str(payload[key]).strip()
        task["updatedAt"] = now_iso()
    elif action == "done":
        task["status"] = "done"
        task["updatedAt"] = now_iso()
    elif action == "reopen":
        task["status"] = "open"
        task["updatedAt"] = now_iso()
    elif action == "delete":
        state["tasks"] = [t for t in state.get("tasks", []) if t.get("id") != task_id]
    else:
        raise ValueError("不支持的操作")

    state["captures"].append(
        make_capture(
            "task_update",
            f"任务{action}：{task.get('title', '')}",
            json.dumps({"action": action, "task": task}, ensure_ascii=False),
            derive_tags(task.get("title", ""), "task_update"),
            derive_signals(task.get("title", "")),
            {"taskId": task_id, "action": action},
        )
    )
    write_state(state)
    return {"state": state, "task": task}


def export_jsonl() -> dict[str, Any]:
    examples = load_training_examples()
    lines = [json.dumps(ex, ensure_ascii=False) for ex in examples]
    content = "\n".join(lines) + ("\n" if lines else "")
    filename = f"learning-assistant-{today_id()}-{len(examples)}-examples.jsonl"
    path = EXPORT_DIR / filename
    path.write_text(content, encoding="utf-8")
    return {"filename": filename, "path": str(path), "count": len(examples), "content": content}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(HERE), **kwargs)

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def send_json(self, code: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/api/state":
            state = read_state()
            # trainingExamples 已移出热状态；只回传轻量计数，不回传整份语料。
            state["trainingExampleCount"] = len(load_training_examples())
            return self.send_json(200, state)
        if self.path == "/api/export":
            return self.send_json(200, export_jsonl())
        if self.path == "/api/health":
            return self.send_json(200, {"ok": True, "dataPath": str(STATE_PATH), "ai": bool(AI_KEY)})
        return super().do_GET()

    def do_POST(self) -> None:
        try:
            payload = read_json_body(self)
            if self.path == "/api/shutdown":
                self.send_json(200, {"ok": True, "message": "本地服务正在关闭"})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            handlers = {
                "/api/schedule": lambda: handle_schedule(payload),
                "/api/chat": lambda: handle_chat(payload),
                "/api/import-url": lambda: handle_import_url(payload),
                "/api/import-manual": lambda: handle_import_manual(payload),
                "/api/task": lambda: handle_task(payload),
                "/api/end-day": lambda: handle_end_day(),
                "/api/curate": lambda: handle_curate(payload),
            }
            handler = handlers.get(self.path)
            if handler is None:
                return self.send_json(404, {"error": "not found"})
            result = handler()
            # 所有返回 state 的写端点统一注入 trainingExampleCount，否则前端 POST 后
            # render() 会因 state.trainingExamples 已迁空而把样本计数错显为 0。
            if isinstance(result, dict) and isinstance(result.get("state"), dict):
                result["state"]["trainingExampleCount"] = len(load_training_examples())
            return self.send_json(200, result)
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        except urllib.error.HTTPError as exc:
            return self.send_json(exc.code, {"error": exc.read().decode("utf-8", "replace")})
        except Exception as exc:
            return self.send_json(500, {"error": str(exc)})


def main() -> None:
    ensure_dirs()
    read_state()
    addr = ("127.0.0.1", PORT)
    httpd = ThreadingHTTPServer(addr, Handler)
    url = f"http://127.0.0.1:{PORT}/"
    print("=" * 64)
    print("  个性化学习助手 本地修正聊天框已启动")
    print(f"  打开: {url}")
    print(f"  数据: {STATE_PATH}")
    print(f"  AI: {'已配置 key' if AI_KEY else '未配置 key，使用本地回退'}")
    print("  退出: Ctrl + C")
    print("=" * 64)
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
