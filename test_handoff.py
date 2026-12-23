import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

import handoff


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.addCleanup(patch.stopall)
        patch.object(handoff, "STATE", self.state).start()
        self.cwd = self.root / "repo with spaces"
        self.cwd.mkdir()
        self.claude_home = self.root / "claude"
        self.session = str(uuid.uuid4())
        directory = self.claude_home / "projects" / "test"
        directory.mkdir(parents=True)
        self.path = directory / (self.session + ".jsonl")
        self.parent = None
        self.accounts = [
            {"id": "main", "provider": "claude", "home": str(self.claude_home)},
            {"id": "main", "provider": "codex", "home": str(self.root / "codex")},
        ]
        self.append("user", {"role": "user", "content": "Build the migration."})
        self.append("assistant", {"role": "assistant", "content": [{"type": "text", "text": "Plan: inspect the schema before editing."}, {"type": "tool_use", "id": "tool1", "name": "Bash", "input": {"command": "pytest migration_test"}}]})
        self.append("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool1", "is_error": True, "content": "Migration test failed: table missing"}]})
        self.append("user", {"role": "user", "content": "Correction: stop at a plan and wait for approval. <img src=\"https://example.invalid/test\">"})
        self.append("assistant", {"role": "assistant", "content": [{"type": "text", "text": "Rate limit reached"}]}, isApiErrorMessage=True, error="rate_limit")
        with self.path.open("a") as stream:
            stream.write('{"partial":')

    def append(self, kind, message, **extra):
        row = {"uuid": str(uuid.uuid4()), "parentUuid": self.parent, "type": kind, "cwd": str(self.cwd), "sessionId": self.session, "message": message, **extra}
        with self.path.open("a") as stream:
            stream.write(json.dumps(row) + "\n")
        self.parent = row["uuid"]

    def test_claude_context_preserves_user_steering_and_tool_evidence(self):
        result = handoff.claude_evidence(self.path)
        self.assertIn("wait for approval", result["lastUser"])
        self.assertEqual(handoff.claude_failure_status(self.path), "rate_limit")
        snapshot = handoff.git_snapshot(str(self.cwd))
        document = handoff.context_document("claude", self.session, result, snapshot)
        self.assertIn("Build the migration.", document)
        self.assertIn("Migration test failed", document)
        self.assertIn("inspect the schema", document)
        self.assertIn("wait for approval", document)
        self.assertIn("<img src=", document)  # QML renders historical text as PlainText.

    def test_redaction(self):
        value = handoff.redacted('{"api_key":"another-secret-key-12345"} Authorization: Bearer test-secret-token')
        self.assertNotIn("another-secret-key-12345", value)
        self.assertNotIn("test-secret-token", value)
        self.assertEqual(value.count("[redacted]"), 2)

    def test_codex_items_retain_plan_command_outcome_and_summary(self):
        self.assertEqual(handoff.codex_item({"type": "plan", "text": "Finish the migration"}), ("Plan", "Finish the migration"))
        outcome = handoff.codex_item({"type": "commandExecution", "command": "pytest", "status": "failed", "exitCode": 1, "aggregatedOutput": "test failed"})
        self.assertIn("exit: 1", outcome[1])
        reason = handoff.codex_item({"type": "reasoning", "summary": ["Use the current worktree"], "content": ["private"]})
        self.assertEqual(reason, ("Reasoning summary", "Use the current worktree"))

    def test_focused_preview_and_launch_preserve_source(self):
        before = self.path.read_bytes()
        with patch.object(handoff, "claude_activity", return_value={}), patch.object(handoff, "accounts", return_value=self.accounts), patch.object(handoff, "launch_terminal") as launch:
            result = handoff.prepare("claude", self.session, "main", self.accounts)
            self.assertEqual(result["status"], "rate_limit")
            doc = self.state / (result["key"] + ".md")
            self.assertEqual(doc.stat().st_mode & 0o777, 0o600)
            transfer = handoff.transfer(result["key"], "codex", "main", "focused")
            self.assertTrue(transfer["ok"])
            self.assertEqual(launch.call_args.args[1], str(self.cwd))
            self.assertIn(str(doc), launch.call_args.args[2])
            with self.assertRaises(handoff.HandoffError):
                handoff.transfer(result["key"], "codex", "main", "focused")
        self.assertEqual(self.path.read_bytes(), before)

    def test_reverse_focused_transfer_allocates_claude_session(self):
        source = {"cwd": str(self.cwd), "branch": "", "entries": [("User", "Fix the bug"), ("Plan", "Run tests")], "lastUser": "Fix the bug", "revision": "fixture-revision", "status": "rate_limit", "path": ""}
        with patch.object(handoff, "codex_evidence", return_value=source), patch.object(handoff, "accounts", return_value=self.accounts), patch.object(handoff, "launch_terminal") as launch:
            preview = handoff.prepare("codex", str(uuid.uuid4()), "main", self.accounts)
            result = handoff.transfer(preview["key"], "claude", "main", "focused")
            self.assertEqual(str(uuid.UUID(result["sessionId"])), result["sessionId"])
            self.assertEqual(launch.call_args.args[0]["newSession"], result["sessionId"])
            self.assertIn("Fix the bug", (self.state / (preview["key"] + ".md")).read_text())

    def test_detect_changed_transcript_before_launch(self):
        with patch.object(handoff, "claude_activity", return_value={}), patch.object(handoff, "accounts", return_value=self.accounts), patch.object(handoff, "launch_terminal") as launch:
            result = handoff.prepare("claude", self.session, "main", self.accounts)
            with self.path.open("a") as stream:
                stream.write("\n")
            with self.assertRaisesRegex(handoff.HandoffError, "changed"):
                handoff.transfer(result["key"], "codex", "main", "focused")
            launch.assert_not_called()

    def test_hook_only_records_limit_events(self):
        data = {"hook_event_name": "StopFailure", "session_id": self.session, "error": "rate_limit"}
        with patch.object(handoff.subprocess, "Popen") as notify:
            handoff.hook_event(data)
            handoff.hook_event(data)
            notify.assert_called_once()
        self.assertEqual(json.loads((self.state / "events.json").read_text())["claude:" + self.session]["error"], "rate_limit")


if __name__ == "__main__":
    unittest.main()
