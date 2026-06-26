#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


PROJECT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_STATE_PATH = PROJECT_DIR / "data" / "assistant_state.json"
DEFAULT_CODEX_ROOT = Path.home() / ".codex" / "sessions"
DEFAULT_CLAUDE_ROOT = Path.home() / ".claude" / "projects"
DEFAULT_CLAUDE_TASKS_ROOT = Path.home() / ".claude" / "tasks"
DEFAULT_CURSOR_DB = Path.home() / "Library/Application Support/Cursor/User/globalStorage/state.vscdb"

IMPORTER_VERSION = "chat-import.v1"
SCHEMA = "personal-os.chatml-jsonl.v1"
SYSTEM_PROMPT = (
    "你是 Kair 的本地个人助手，理解他的日程、表达习惯、长期目标、"
    "工程工作流、研究偏好和隐私边界。回答要具体、可执行、证据优先，"
    "默认本地优先，不把原始隐私数据上传。"
)


@dataclass
class Turn:
    role: str
    content: str
    source: str
    source_file: str
    session_id: str
    line: int | None = None
    created_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Conversation:
    source: str
    source_file: str
    session_id: str
    turns: list[Turn]
    metadata: dict[str, Any] = field(default_factory=dict)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def short_hash(value: str, length: int = 16) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def load_json_line(line: str, stats: Counter[str], label: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(line)
        return obj if isinstance(obj, dict) else None
    except Exception:
        stats[f"{label}_json_errors"] += 1
        return None


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "version": "personal-os.local.v1",
            "createdAt": now_iso(),
            "updatedAt": now_iso(),
            "profile": {"exportSchema": SCHEMA},
            "messages": [],
            "captures": [],
            "library": [],
            "tasks": [],
            "trainingExamples": [],
            "dailyReviews": [],
        }
    with path.open("r", encoding="utf-8") as f:
        state = json.load(f)
    state.setdefault("profile", {}).setdefault("exportSchema", SCHEMA)
    state.setdefault("messages", [])
    state.setdefault("captures", [])
    state.setdefault("library", [])
    state.setdefault("tasks", [])
    state.setdefault("trainingExamples", [])
    state.setdefault("dailyReviews", [])
    return state


def text_from_content(content: Any, *, provider: str) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
            continue
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if provider == "claude" and block_type != "text":
            continue
        if provider == "codex" and block_type not in {None, "text", "input_text", "output_text"}:
            continue
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text)
    return "\n\n".join(parts)


def clean_common(text: str) -> str:
    text = text.replace("\x00", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    return text.strip()


def clean_codex_user(text: str) -> str:
    text = clean_common(text)
    marker = "## My request for Codex:"
    if marker in text:
        text = text.rsplit(marker, 1)[1]

    text = re.sub(r"(?s)<environment_context>.*?</environment_context>", "", text)
    text = re.sub(r"(?s)<INSTRUCTIONS>.*?</INSTRUCTIONS>", "", text)
    text = re.sub(r"(?m)^# AGENTS\.md instructions\s*", "", text)
    text = clean_common(text)

    if text.startswith("<turn_aborted>"):
        return ""
    if text.startswith("# Files mentioned by the user:") or text.startswith("# In app browser:"):
        return ""
    if not text:
        return ""
    return text


def clean_assistant_or_claude(text: str) -> str:
    text = clean_common(text)
    if text.startswith("This session is being continued from a previous conversation"):
        return ""
    if text.startswith("<turn_aborted>"):
        return ""
    return text


def truncate_text(text: str, limit: int) -> tuple[str, bool]:
    if limit <= 0 or len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "\n\n[因训练样本长度限制已截断]", True


def parse_codex(root: Path, stats: Counter[str]) -> Iterable[Conversation]:
    if not root.exists():
        stats["codex_root_missing"] += 1
        return

    for path in sorted(root.rglob("*.jsonl")):
        stats["codex_files"] += 1
        turns: list[Turn] = []
        session_id = path.stem
        try:
            with path.open("r", encoding="utf-8") as f:
                for line_no, line in enumerate(f, 1):
                    if not line.strip():
                        continue
                    obj = load_json_line(line, stats, "codex")
                    if not obj:
                        continue
                    if obj.get("type") == "session_meta":
                        payload = obj.get("payload")
                        if isinstance(payload, dict) and payload.get("id"):
                            session_id = str(payload["id"])
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    if payload.get("type") != "message":
                        continue
                    role = payload.get("role")
                    if role not in {"user", "assistant"}:
                        continue
                    raw_text = text_from_content(payload.get("content"), provider="codex")
                    text = clean_codex_user(raw_text) if role == "user" else clean_assistant_or_claude(raw_text)
                    if not text:
                        stats["codex_noise_messages_skipped"] += 1
                        continue
                    turns.append(
                        Turn(
                            role=role,
                            content=text,
                            source="codex_session",
                            source_file=str(path),
                            session_id=session_id,
                            line=line_no,
                            created_at=obj.get("timestamp") or payload.get("createdAt"),
                            metadata={"phase": payload.get("phase")},
                        )
                    )
        except Exception as exc:
            stats["codex_file_errors"] += 1
            stats[f"codex_error:{type(exc).__name__}"] += 1
            continue

        if turns:
            stats["codex_conversations"] += 1
            stats["codex_turns"] += len(turns)
            yield Conversation("codex_session", str(path), session_id, turns)
        else:
            stats["codex_empty_conversations"] += 1


def parse_claude(root: Path, stats: Counter[str], *, include_subagents: bool = False) -> Iterable[Conversation]:
    if not root.exists():
        stats["claude_root_missing"] += 1
        return

    for path in sorted(root.rglob("*.jsonl")):
        in_subagent = "/subagents/" in str(path)
        if in_subagent and not include_subagents:
            stats["claude_subagent_files_skipped"] += 1
            continue
        stats["claude_files"] += 1
        turns: list[Turn] = []
        session_id = path.stem
        try:
            with path.open("r", encoding="utf-8") as f:
                for line_no, line in enumerate(f, 1):
                    if not line.strip():
                        continue
                    obj = load_json_line(line, stats, "claude")
                    if not obj:
                        continue
                    if obj.get("isSidechain"):
                        stats["claude_sidechain_messages_skipped"] += 1
                        continue
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    role = msg.get("role") or obj.get("role") or obj.get("type")
                    if role not in {"user", "assistant"}:
                        continue
                    content = msg.get("content") if "content" in msg else obj.get("content")
                    text = clean_assistant_or_claude(text_from_content(content, provider="claude"))
                    if not text:
                        stats["claude_noise_messages_skipped"] += 1
                        continue
                    turns.append(
                        Turn(
                            role=role,
                            content=text,
                            source="claude_chat",
                            source_file=str(path),
                            session_id=session_id,
                            line=line_no,
                            created_at=obj.get("timestamp") or msg.get("created_at") or obj.get("createdAt"),
                        )
                    )
        except Exception as exc:
            stats["claude_file_errors"] += 1
            stats[f"claude_error:{type(exc).__name__}"] += 1
            continue

        if turns:
            stats["claude_conversations"] += 1
            stats["claude_turns"] += len(turns)
            yield Conversation("claude_chat", str(path), session_id, turns)
        else:
            stats["claude_empty_conversations"] += 1


def parse_cursor(db_path: Path, stats: Counter[str]) -> Iterable[Conversation]:
    if not db_path.exists():
        stats["cursor_db_missing"] += 1
        return

    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except Exception as exc:
        stats["cursor_open_errors"] += 1
        stats[f"cursor_error:{type(exc).__name__}"] += 1
        return

    try:
        composer_rows = con.execute(
            "select key, value from cursorDiskKV where key like 'composerData:%'"
        ).fetchall()
        stats["cursor_composer_records"] = len(composer_rows)

        for key, value in composer_rows:
            if value is None:
                stats["cursor_empty_composers"] += 1
                continue
            try:
                composer = json.loads(as_text(value))
            except Exception:
                stats["cursor_composer_json_errors"] += 1
                continue

            composer_id = str(composer.get("composerId") or key.split(":", 1)[-1])
            headers = composer.get("fullConversationHeadersOnly")
            if not isinstance(headers, list) or not headers:
                stats["cursor_composers_without_headers"] += 1
                continue

            turns: list[Turn] = []
            for index, header in enumerate(headers):
                if not isinstance(header, dict):
                    continue
                bubble_id = header.get("bubbleId")
                if not bubble_id:
                    continue
                header_type = header.get("type")
                if header_type not in {1, 2}:
                    continue
                grouping = header.get("grouping") if isinstance(header.get("grouping"), dict) else {}
                if grouping.get("isRenderable") is False or grouping.get("isSimulatedMsg"):
                    stats["cursor_simulated_or_hidden_bubbles_skipped"] += 1
                    continue

                bubble_key = f"bubbleId:{composer_id}:{bubble_id}"
                row = con.execute("select value from cursorDiskKV where key = ?", (bubble_key,)).fetchone()
                if not row or row[0] is None:
                    stats["cursor_missing_bubbles"] += 1
                    continue
                try:
                    bubble = json.loads(as_text(row[0]))
                except Exception:
                    stats["cursor_bubble_json_errors"] += 1
                    continue

                bubble_type = bubble.get("type", header_type)
                role = "user" if bubble_type == 1 else "assistant" if bubble_type == 2 else ""
                if not role:
                    continue
                if bubble.get("toolFormerData") or bubble.get("capabilityType"):
                    stats["cursor_tool_bubbles_skipped"] += 1
                    continue
                text = clean_common(str(bubble.get("text") or ""))
                if not text:
                    stats["cursor_empty_bubbles_skipped"] += 1
                    continue
                turns.append(
                    Turn(
                        role=role,
                        content=text,
                        source="cursor_composer",
                        source_file=str(db_path),
                        session_id=composer_id,
                        line=index + 1,
                        created_at=bubble.get("createdAt")
                        or composer.get("createdAt")
                        or composer.get("lastUpdatedAt"),
                        metadata={"bubbleId": str(bubble_id), "composerName": composer.get("name")},
                    )
                )

            if turns:
                stats["cursor_conversations"] += 1
                stats["cursor_turns"] += len(turns)
                yield Conversation(
                    "cursor_composer",
                    str(db_path),
                    composer_id,
                    turns,
                    {"composerName": composer.get("name")},
                )
            else:
                stats["cursor_empty_conversations"] += 1
    except Exception as exc:
        stats["cursor_read_errors"] += 1
        stats[f"cursor_error:{type(exc).__name__}"] += 1
    finally:
        con.close()


def count_claude_tasks(root: Path, stats: Counter[str]) -> None:
    if root.exists():
        stats["claude_task_metadata_files_seen"] = len(list(root.rglob("*.json")))


def merge_consecutive(turns: list[Turn]) -> list[Turn]:
    merged: list[Turn] = []
    for turn in turns:
        if merged and merged[-1].role == turn.role:
            merged[-1].content = merged[-1].content.rstrip() + "\n\n" + turn.content.strip()
            merged[-1].metadata.setdefault("mergedLines", []).append(turn.line)
            if turn.created_at:
                merged[-1].metadata["lastMergedAt"] = turn.created_at
        else:
            merged.append(turn)
    return merged


def trim_trainable_window(turns: list[Turn]) -> list[Turn]:
    window = list(turns)
    while window and window[0].role != "user":
        window.pop(0)
    while window and window[-1].role != "assistant":
        window.pop()
    roles = {turn.role for turn in window}
    if "user" not in roles or "assistant" not in roles:
        return []
    return window


def split_windows(
    turns: list[Turn],
    *,
    max_window_messages: int,
    max_example_chars: int,
) -> list[list[Turn]]:
    windows: list[list[Turn]] = []
    current: list[Turn] = []
    current_chars = 0

    for turn in turns:
        current.append(turn)
        current_chars += len(turn.content)
        should_close = (
            turn.role == "assistant"
            and current
            and (len(current) >= max_window_messages or current_chars >= max_example_chars)
        )
        if should_close:
            trimmed = trim_trainable_window(current)
            if trimmed:
                windows.append(trimmed)
            current = []
            current_chars = 0

    trimmed = trim_trainable_window(current)
    if trimmed:
        windows.append(trimmed)
    return windows


def make_example(
    conv: Conversation,
    window: list[Turn],
    *,
    window_index: int,
    imported_at: str,
    max_message_chars: int,
    stats: Counter[str],
) -> dict[str, Any]:
    messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    truncated = 0
    for turn in window:
        content, was_truncated = truncate_text(turn.content, max_message_chars)
        if was_truncated:
            truncated += 1
        messages.append({"role": turn.role, "content": content})

    content_hash = short_hash(json.dumps(messages[1:], ensure_ascii=False, sort_keys=True), 24)
    char_count = sum(len(msg["content"]) for msg in messages)
    first = window[0]
    last = window[-1]
    if truncated:
        stats["messages_truncated_for_sample"] += truncated

    return {
        "id": f"train_import_{content_hash}",
        "createdAt": imported_at,
        "sourceCaptureId": None,
        "schema": SCHEMA,
        "messages": messages,
        "tags": ["imported_chat_sample", conv.source, "training_data", "behavior_pattern"],
        "signals": ["chat_style", "workflow_pattern", "local_training_corpus"],
        "metadata": {
            "source": conv.source,
            "sourceFile": conv.source_file,
            "sessionId": conv.session_id,
            "windowIndex": window_index,
            "messageCount": len(messages),
            "turnCount": len(window),
            "charCount": char_count,
            "firstLine": first.line,
            "lastLine": last.line,
            "firstCreatedAt": first.created_at,
            "lastCreatedAt": last.created_at,
            "importedAt": imported_at,
            "importerVersion": IMPORTER_VERSION,
            "importHash": content_hash,
            "reviewState": "imported_unreviewed",
            "truncatedMessages": truncated,
            **conv.metadata,
        },
    }


def existing_import_hashes(state: dict[str, Any]) -> set[str]:
    hashes: set[str] = set()
    for example in state.get("trainingExamples", []):
        metadata = example.get("metadata") if isinstance(example.get("metadata"), dict) else {}
        value = metadata.get("importHash")
        if value:
            hashes.add(str(value))
        messages = example.get("messages")
        if isinstance(messages, list):
            hashes.add(short_hash(json.dumps(messages[1:] if messages[:1] and messages[0].get("role") == "system" else messages, ensure_ascii=False, sort_keys=True), 24))
    return hashes


def build_examples(
    conversations: Iterable[Conversation],
    *,
    imported_at: str,
    existing_hashes: set[str],
    max_window_messages: int,
    max_example_chars: int,
    max_message_chars: int,
    stats: Counter[str],
) -> list[dict[str, Any]]:
    examples: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()

    for conv in conversations:
        turns = merge_consecutive(conv.turns)
        windows = split_windows(
            turns,
            max_window_messages=max_window_messages,
            max_example_chars=max_example_chars,
        )
        if not windows:
            stats[f"{conv.source}_no_trainable_windows"] += 1
            continue
        stats[f"{conv.source}_windows"] += len(windows)
        for window_index, window in enumerate(windows):
            example = make_example(
                conv,
                window,
                window_index=window_index,
                imported_at=imported_at,
                max_message_chars=max_message_chars,
                stats=stats,
            )
            import_hash = example["metadata"]["importHash"]
            if import_hash in existing_hashes or import_hash in seen_hashes:
                stats["duplicate_examples_skipped"] += 1
                continue
            seen_hashes.add(import_hash)
            examples.append(example)
            stats[f"{conv.source}_examples_prepared"] += 1

    return examples


def make_import_capture(imported_at: str, report: dict[str, Any]) -> dict[str, Any]:
    summary = report["summary"]
    content = (
        "已从本机历史聊天导入训练样本。\n"
        f"新增样本：{summary['examplesAdded']}。\n"
        f"扫描来源：Codex {summary.get('codexFiles', 0)} 个会话文件，"
        f"Claude {summary.get('claudeFiles', 0)} 个主会话文件，"
        f"Cursor {summary.get('cursorComposerRecords', 0)} 个 composer 记录。\n"
        "规则：只保留用户/助手可见文本，排除环境注入、工具调用、thinking、subagent 日志和空内容。"
    )
    return {
        "id": f"cap_import_{short_hash(imported_at + json.dumps(summary, sort_keys=True), 12)}",
        "source": "chat_import",
        "title": "已导入本地 AI 聊天样本",
        "content": content,
        "createdAt": imported_at,
        "status": "curated",
        "tags": ["chat_import", "training_data", "behavior_pattern", "local_first"],
        "signals": ["collects_training_corpus", "needs_local_privacy"],
        "metadata": {
            "importedAt": imported_at,
            "importerVersion": IMPORTER_VERSION,
            "reportPath": report.get("reportPath"),
            "exportPath": report.get("exportPath"),
            "examplesAdded": summary["examplesAdded"],
        },
    }


def summarize(stats: Counter[str], examples_added: int, examples_before: int) -> dict[str, Any]:
    return {
        "examplesBefore": examples_before,
        "examplesAdded": examples_added,
        "examplesAfter": examples_before + examples_added,
        "codexFiles": stats.get("codex_files", 0),
        "codexConversations": stats.get("codex_conversations", 0),
        "codexTurns": stats.get("codex_turns", 0),
        "codexExamples": stats.get("codex_session_examples_prepared", 0),
        "claudeFiles": stats.get("claude_files", 0),
        "claudeSubagentFilesSkipped": stats.get("claude_subagent_files_skipped", 0),
        "claudeTaskMetadataFilesSeen": stats.get("claude_task_metadata_files_seen", 0),
        "claudeConversations": stats.get("claude_conversations", 0),
        "claudeTurns": stats.get("claude_turns", 0),
        "claudeExamples": stats.get("claude_chat_examples_prepared", 0),
        "cursorComposerRecords": stats.get("cursor_composer_records", 0),
        "cursorConversations": stats.get("cursor_conversations", 0),
        "cursorTurns": stats.get("cursor_turns", 0),
        "cursorExamples": stats.get("cursor_composer_examples_prepared", 0),
        "duplicatesSkipped": stats.get("duplicate_examples_skipped", 0),
        "truncatedMessages": stats.get("messages_truncated_for_sample", 0),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导入本地 Codex、Claude 和 Cursor 聊天记录作为个人操作系统训练样本。")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--codex-root", type=Path, default=DEFAULT_CODEX_ROOT)
    parser.add_argument("--claude-root", type=Path, default=DEFAULT_CLAUDE_ROOT)
    parser.add_argument("--claude-tasks-root", type=Path, default=DEFAULT_CLAUDE_TASKS_ROOT)
    parser.add_argument("--cursor-db", type=Path, default=DEFAULT_CURSOR_DB)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-codex", action="store_true")
    parser.add_argument("--no-claude", action="store_true")
    parser.add_argument("--no-cursor", action="store_true")
    parser.add_argument("--include-claude-subagents", action="store_true")
    parser.add_argument("--max-window-messages", type=int, default=14)
    parser.add_argument("--max-example-chars", type=int, default=36_000)
    parser.add_argument("--max-message-chars", type=int, default=22_000)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    imported_at = now_iso()
    stats: Counter[str] = Counter()
    state = read_state(args.state)
    existing_hashes = existing_import_hashes(state)
    examples_before = len(state.get("trainingExamples", []))

    conversations: list[Conversation] = []
    if not args.no_codex:
        conversations.extend(parse_codex(args.codex_root, stats))
    if not args.no_claude:
        conversations.extend(parse_claude(args.claude_root, stats, include_subagents=args.include_claude_subagents))
        count_claude_tasks(args.claude_tasks_root, stats)
    if not args.no_cursor:
        conversations.extend(parse_cursor(args.cursor_db, stats))

    examples = build_examples(
        conversations,
        imported_at=imported_at,
        existing_hashes=existing_hashes,
        max_window_messages=args.max_window_messages,
        max_example_chars=args.max_example_chars,
        max_message_chars=args.max_message_chars,
        stats=stats,
    )

    summary = summarize(stats, len(examples), examples_before)
    report: dict[str, Any] = {
        "importedAt": imported_at,
        "dryRun": bool(args.dry_run),
        "statePath": str(args.state),
        "summary": summary,
        "stats": dict(sorted(stats.items())),
        "reportPath": None,
        "exportPath": None,
        "backupPath": None,
        "notes": [
            "Claude task metadata files are counted but not imported as chat samples because they are task records, not user/assistant turns.",
            "Claude subagent logs are skipped by default to avoid importing internal execution traces.",
            "Cursor samples are extracted from composerData plus bubbleId rows and skip tool/simulated/hidden bubbles.",
        ],
    }

    if args.dry_run:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    data_dir = args.state.parent
    backups_dir = data_dir / "backups"
    reports_dir = data_dir / "import_reports"
    exports_dir = PROJECT_DIR / "exports"
    backups_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)
    exports_dir.mkdir(parents=True, exist_ok=True)

    stamp = re.sub(r"[^0-9A-Za-z]+", "-", imported_at).strip("-")
    if args.state.exists():
        backup_path = backups_dir / f"assistant_state.before-chat-import-{stamp}.json"
        shutil.copy2(args.state, backup_path)
        report["backupPath"] = str(backup_path)

    state.setdefault("trainingExamples", []).extend(examples)
    state.setdefault("captures", []).append(make_import_capture(imported_at, report))
    state["updatedAt"] = now_iso()

    export_path = exports_dir / f"imported-chat-samples-{stamp}-{len(examples)}.jsonl"
    export_path.write_text("\n".join(json.dumps(ex, ensure_ascii=False) for ex in examples) + ("\n" if examples else ""), encoding="utf-8")
    report["exportPath"] = str(export_path)

    report_path = reports_dir / f"chat-import-{stamp}.json"
    report["reportPath"] = str(report_path)
    state["captures"][-1]["metadata"]["reportPath"] = str(report_path)
    state["captures"][-1]["metadata"]["exportPath"] = str(export_path)

    atomic_write_json(args.state, state)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
