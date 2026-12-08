import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import agent
from react_agent import act, observe
from status import AgentStatus


class FakeToolCall:
    def __init__(self, call_id, name, arguments):
        self.id = call_id
        self.type = "function"
        self.function = SimpleNamespace(
            name=name,
            arguments=json.dumps(arguments),
        )

    def model_dump(self):
        return {
            "id": self.id,
            "type": self.type,
            "function": {
                "name": self.function.name,
                "arguments": self.function.arguments,
            },
        }


class FakeMessage:
    def __init__(self, tool_calls):
        self.tool_calls = tool_calls

    def model_dump(self):
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [call.model_dump() for call in self.tool_calls],
        }


class FileToolSecurityTest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.base = Path(temp_dir.name).resolve()
        self.root = self.base / "workspace"
        self.root.mkdir()

        root_patch = patch.object(agent, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def test_path_inside_root_is_allowed(self):
        self.assertEqual(agent._safe_path("notes.txt"), self.root / "notes.txt")

    def test_parent_path_is_rejected(self):
        with self.assertRaises(ValueError):
            agent._safe_path("../outside.txt")

    def test_absolute_path_outside_root_is_rejected(self):
        outside = self.base / "outside.txt"

        with self.assertRaises(ValueError):
            agent._safe_path(str(outside))

    def test_move_outside_root_is_rejected_without_side_effects(self):
        source = self.root / "source.txt"
        source.write_text("original", encoding="utf-8")
        target = self.base / "outside.txt"

        with self.assertRaises(ValueError):
            agent.move_file("source.txt", str(target))

        self.assertTrue(source.exists())
        self.assertFalse(target.exists())
        self.assertEqual(source.read_text(encoding="utf-8"), "original")

    def test_run_command_is_disabled_without_spawning_process(self):
        with patch.object(agent, "ALLOW_COMMANDS", False):
            with patch("subprocess.run") as subprocess_run:
                result = agent.run_command("echo hello")

        subprocess_run.assert_not_called()
        self.assertIn("已禁用", result)

    def test_symlink_cannot_escape_root(self):
        outside = self.base / "outside"
        outside.mkdir()
        link = self.root / "outside-link"

        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation is unavailable: {exc}")

        with self.assertRaises(ValueError):
            agent._safe_path("outside-link/secret.txt")


class WriteConfirmationTest(unittest.IsolatedAsyncioTestCase):
    def make_state(self, tool_calls):
        return AgentStatus(
            messages=[],
            status="ACT",
            last_message=FakeMessage(tool_calls),
        )

    def delete_call(self, call_id="call-delete"):
        return FakeToolCall(
            call_id,
            "delete_file",
            {"file_path": "notes.txt"},
        )

    async def test_approved_write_calls_tool(self):
        state = self.make_state([self.delete_call()])
        session = SimpleNamespace(
            call_tool=AsyncMock(return_value="删除成功"),
        )
        confirm = AsyncMock(return_value=True)

        await act(state, session, confirm_tool=confirm)

        confirm.assert_awaited_once_with(state.last_message.tool_calls[0])
        session.call_tool.assert_awaited_once_with(
            "delete_file",
            {"file_path": "notes.txt"},
        )
        self.assertTrue(state.pending_results[0]["ok"])

    async def test_rejected_write_does_not_call_tool_and_returns_tool_message(self):
        state = self.make_state([self.delete_call()])
        session = SimpleNamespace(call_tool=AsyncMock())
        confirm = AsyncMock(return_value=False)

        await act(state, session, confirm_tool=confirm)

        session.call_tool.assert_not_awaited()
        result = state.pending_results[0]
        self.assertFalse(result["ok"])
        self.assertEqual(result["tool_call_id"], "call-delete")

        observe(state)
        tool_message = state.messages[-1]
        self.assertEqual(tool_message["role"], "tool")
        self.assertEqual(tool_message["tool_call_id"], "call-delete")
        self.assertFalse(json.loads(tool_message["content"])["ok"])

    async def test_write_without_confirmation_callback_is_rejected(self):
        state = self.make_state([self.delete_call()])
        session = SimpleNamespace(call_tool=AsyncMock())

        await act(state, session)

        session.call_tool.assert_not_awaited()
        self.assertFalse(state.pending_results[0]["ok"])

    async def test_rejected_write_keeps_original_result_order(self):
        read = FakeToolCall("call-read", "read_file", {"file_path": "notes.txt"})
        delete = self.delete_call()
        state = self.make_state([read, delete])
        session = SimpleNamespace(
            call_tool=AsyncMock(return_value="file contents"),
        )
        confirm = AsyncMock(return_value=False)

        await act(state, session, confirm_tool=confirm)

        self.assertEqual(
            [item["tool_call_id"] for item in state.pending_results],
            ["call-read", "call-delete"],
        )
        session.call_tool.assert_awaited_once_with(
            "read_file",
            {"file_path": "notes.txt"},
        )


if __name__ == "__main__":
    unittest.main()
