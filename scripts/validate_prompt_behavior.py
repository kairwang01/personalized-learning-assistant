#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import tempfile
from pathlib import Path
from typing import Any


PROJECT_DIR = Path(__file__).resolve().parents[1]
SERVER_PATH = PROJECT_DIR / "server.py"


def load_server():
    spec = importlib.util.spec_from_file_location("personal_os_server", SERVER_PATH)
    if not spec or not spec.loader:
        raise RuntimeError("Unable to load server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def seed_state(server: Any) -> dict[str, Any]:
    state = server.default_state()
    state["trainingExamples"].append(
        {
            "id": "train_validation_seed_memory",
            "createdAt": server.now_iso(),
            "sourceCaptureId": None,
            "schema": "personal-os.chatml-jsonl.v1",
            "tags": ["validation_seed", "behavior_pattern", "training_data", "local_first"],
            "signals": ["prefers_structured_steps", "needs_local_privacy", "collects_training_corpus"],
            "messages": [
                {
                    "role": "system",
                    "content": "你是 Kair 的本地个性化学习修正助手。",
                },
                {
                    "role": "user",
                    "content": "以后辅导我时，你要像 1 对 1 老师一样先看我的历史纠正，不要让我重贴 Claude、Cursor 或 Codex 聊天。",
                },
                {
                    "role": "assistant",
                    "content": "我会优先读取本地记忆和纠正样本，先指出偏差，再给下一步练习。",
                },
            ],
            "metadata": {
                "source": "validation_seed",
                "importHash": "validation_seed_memory",
                "reviewState": "curated",
            },
        }
    )
    state["captures"].append(
        {
            "id": "cap_validation_seed_preference",
            "source": "validation_seed",
            "title": "Kair 学习修正偏好",
            "content": "Kair 偏好：学习助手前期要在聊天框里做 1 对 1 辅助；用户纠正 AI 时，要把纠正当成高价值个性化样本。",
            "createdAt": server.now_iso(),
            "status": "curated",
            "tags": ["validation_seed", "behavior_pattern", "local_first"],
            "signals": ["prefers_structured_steps", "needs_local_privacy"],
            "metadata": {},
        }
    )
    server.write_state(state)
    return state


def run_validation() -> dict[str, Any]:
    server = load_server()
    with tempfile.TemporaryDirectory(prefix="personal-os-prompt-validation-") as tmp:
        tmp_path = Path(tmp)
        server.DATA_DIR = tmp_path / "data"
        server.EXPORT_DIR = tmp_path / "exports"
        server.STATE_PATH = server.DATA_DIR / "assistant_state.json"
        # trainingExamples / 审计 等派生路径在 import 时基于真实 DATA_DIR 计算，
        # 测试必须一并改到临时目录，否则会读写真实数据。
        server.TRAINING_DIR = server.DATA_DIR / "training"
        server.TRAINING_PATH = server.TRAINING_DIR / "examples.jsonl"
        server.AUDIT_PATH = server.DATA_DIR / "audit.log"
        server._TRAINING_CACHE = None
        server._TRAINING_CACHE_MTIME = None
        server._TOOLCALL_SUPPORT = None
        server.AI_KEY = ""
        seed_state(server)
        system_prompt = server.build_system_prompt(server.read_state(), [], [])
        assert_true("Intake" in system_prompt and "Verify" in system_prompt and "Hand-off" in system_prompt,
                    "system prompt should include the agentic work loop")
        assert_true("不使用泄漏源码" in system_prompt, "system prompt should reject leaked-source reliance")
        assert_true("PTE Core" in system_prompt and "博士学习" in system_prompt,
                    "system prompt should include the two learning tracks")

        prompt = (
            "我刚才纠正你：这个产品不是泛泛个人操作系统，而是个性化学习助手。"
            "请根据我过去的学习修正偏好，验证你是否会调用本地记忆。"
            "同时帮我安排明天 09:00 复盘今天的纠正样本，并记住前期你就是聊天框里的 1 对 1 老师。"
        )
        result = server.handle_chat({"message": prompt})
        reply = result["reply"]["content"]
        tool_names = [receipt["name"] for receipt in result["toolReceipts"]]
        tool_status = {receipt["name"]: receipt["status"] for receipt in result["toolReceipts"]}
        memory_context = result["memoryContext"]
        final_state = result["state"]

        assert_true("local_capture.write" in tool_names, "capture write receipt missing")
        assert_true("local_memory.search" in tool_names, "memory search receipt missing")
        assert_true(tool_status.get("local_memory.search") == "completed", "memory search should find seed memory")
        assert_true("local_task.create" in tool_names, "task creation receipt missing")
        assert_true(bool(result["task"]), "task object missing")
        assert_true(len(memory_context) >= 1, "memory context should not be empty")
        assert_true(
            any("1 对 1" in item.get("excerpt", "") or "纠正" in item.get("excerpt", "") for item in memory_context),
            "memory context did not include seeded preference",
        )
        assert_true("已执行本地工具" in reply, "reply should summarize local tool receipts")
        assert_true("已检索本地记忆" in reply, "reply should summarize memory retrieval")
        assert_true(not reply.startswith("我已经把这次对话"), "reply should not start with debug/audit text")
        assert_true(
            any(word in reply for word in ["学习修正", "1 对 1", "纠正", "校准"]),
            "reply should acknowledge the personalized learning correction frame",
        )

        pte_result = server.handle_chat({"message": "我想开始pte学习，请你帮助我"})
        pte_reply = pte_result["reply"]["content"]
        assert_true(not pte_reply.startswith("我已经把这次对话"), "PTE reply should not start with debug/audit text")
        assert_true("PTE Core" in pte_reply, "PTE reply should explicitly use PTE Core")
        assert_true("CLB 7" in pte_reply and "CLB 9+" in pte_reply, "PTE reply should include immigration score targets")
        assert_true("第一周安排" in pte_reply, "PTE reply should include a concrete first-week plan")
        assert_true("识别标签" not in pte_reply, "PTE reply should not expose internal tag metadata")
        pte_reply_tags = pte_result["reply"].get("tags", [])
        assert_true("schedule" not in pte_reply_tags, "PTE study-plan replies should not be tagged as calendar schedule intent")
        dual_result = server.handle_chat({
            "message": "我现在开始学 PTE，同时博士学习也要推进。请作为 1 对 1 老师给我今天的双轨计划，并把 PTE 诊断作为任务。"
        })
        dual_reply = dual_result["reply"]["content"]
        dual_tools = [receipt["name"] for receipt in dual_result["toolReceipts"]]
        dual_signals = dual_result["reply"].get("signals", [])
        assert_true("PTE" in dual_reply and ("博士" in dual_reply or "PhD" in dual_reply),
                    "dual-track reply should mention both PTE and PhD study")
        assert_true("双轨" in dual_reply and "诊断" in dual_reply,
                    "dual-track reply should include a concrete diagnostic plan")
        assert_true("local_capture.write" in dual_tools, "dual-track capture receipt missing")
        assert_true("local_memory.search" in dual_tools, "dual-track memory receipt missing")
        assert_true("local_task.create" in dual_tools, "dual-track task receipt missing")
        assert_true("dual_track_learning_plan" in dual_signals,
                    "dual-track assistant reply should preserve dual-track learning signal")
        # 配了 key 跑真 function-calling 时，收据必须带 source=tool_call 而非硬编码（离线跳过）。
        if server.AI_KEY:
            assert_true(
                any(r.get("metadata", {}).get("source") == "tool_call" for r in result["toolReceipts"]),
                "with a key configured, at least one receipt must come from a real tool_call",
            )
        assert_true(len(final_state.get("toolRuns", [])) >= 3, "tool runs were not persisted in state")
        assert_true(len(final_state.get("captures", [])) >= 2, "chat capture was not persisted")
        assert_true(any(task.get("status") == "open" for task in final_state.get("tasks", [])), "open task missing")

        return {
            "ok": True,
            "prompt": prompt,
            "toolReceipts": result["toolReceipts"],
            "memoryContext": memory_context,
            "replyPreview": reply[:900],
            "pteReplyPreview": pte_reply[:900],
            "dualTrackReplyPreview": dual_reply[:900],
            "stateCounts": {
                "captures": len(final_state.get("captures", [])),
                "tasks": len(final_state.get("tasks", [])),
                "toolRuns": len(final_state.get("toolRuns", [])),
                "trainingExamples": len(final_state.get("trainingExamples", [])),
            },
            "tempStatePath": str(server.STATE_PATH),
        }


def main() -> int:
    print(json.dumps(run_validation(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
