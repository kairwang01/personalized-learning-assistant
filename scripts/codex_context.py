#!/usr/bin/env python3
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


PROJECT_DIR = Path(__file__).resolve().parents[1]
STATE_PATH = PROJECT_DIR / "data" / "assistant_state.json"
TRAINING_PATH = PROJECT_DIR / "data" / "training" / "examples.jsonl"
DEFAULT_URL = "http://127.0.0.1:8765"


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"_error": str(exc)}


def count_jsonl(path: Path) -> int:
    if not path.exists():
        return 0
    count = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                count += 1
    return count


def port_open(host: str = "127.0.0.1", port: int = 8765) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex((host, port)) == 0


def fetch_health() -> dict[str, Any]:
    try:
        with urllib.request.urlopen(DEFAULT_URL + "/api/health", timeout=1.5) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def main() -> int:
    state = load_json(STATE_PATH)
    today = state.get("today", {}) if isinstance(state, dict) else {}
    tasks = state.get("tasks", []) if isinstance(state, dict) else []
    captures = state.get("captures", []) if isinstance(state, dict) else []
    tool_runs = state.get("toolRuns", []) if isinstance(state, dict) else []
    library = state.get("library", []) if isinstance(state, dict) else []
    open_tasks = [task for task in tasks if task.get("status") == "open"][:5]
    raw_captures = [cap for cap in captures if cap.get("status") == "raw"]

    output = {
        "project": "personal-assistant",
        "path": str(PROJECT_DIR),
        "url": DEFAULT_URL + "/",
        "desktopLauncher": "/Users/kair/Desktop/启动个性化学习助手.command",
        "server": {
            "portOpen": port_open(),
            "health": fetch_health(),
        },
        "localState": {
            "statePath": str(STATE_PATH),
            "stateExists": STATE_PATH.exists(),
            "date": today.get("date"),
            "focus": today.get("focus"),
            "messages": len(state.get("messages", [])) if isinstance(state, dict) else 0,
            "captures": len(captures),
            "rawCaptures": len(raw_captures),
            "tasks": len(tasks),
            "openTasks": len([task for task in tasks if task.get("status") == "open"]),
            "libraryItems": len(library),
            "toolRuns": len(tool_runs),
            "trainingExamples": count_jsonl(TRAINING_PATH),
            "recentOpenTasks": [
                {
                    "id": task.get("id"),
                    "title": task.get("title"),
                    "priority": task.get("priority"),
                    "due": task.get("due"),
                }
                for task in open_tasks
            ],
        },
        "codexWorkflow": {
            "readFirst": [
                "/Users/kair/kairwang/HANDOFF.md",
                "/Users/kair/kairwang/.memory/MEMORY.md",
                "/Users/kair/kairwang/.memory/projects/personal-assistant.md",
                str(PROJECT_DIR / "AGENTS.md"),
            ],
            "validate": [
                "python3 -m py_compile server.py scripts/validate_prompt_behavior.py scripts/import_chat_samples.py",
                "python3 scripts/validate_prompt_behavior.py",
            ],
        },
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
