import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

import handoff


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "omarchy" / "agent-handoff"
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

    def test_shell_command_output_is_evidence_not_instruction(self):
        self.append("user", {"role": "user", "content": "<bash-input>git push</bash-input>"})
        self.append("user", {"role": "user", "content": "<bash-stdout>Everything up-to-date</bash-stdout><bash-stderr></bash-stderr>"})
        result = handoff.claude_evidence(self.path)
        self.assertIn("wait for approval", result["lastUser"])
        self.assertFalse([text for kind, text in result["entries"] if kind == "User" and "<bash-" in text])
        self.assertTrue([text for kind, text in result["entries"] if kind == "Command" and "Everything up-to-date" in text])

    def test_claude_continuation_shows_original_task_title(self):
        key, session = "a" * 32, str(uuid.uuid4())
        self.state.mkdir(parents=True, exist_ok=True)
        link = {"launched": True, "destination": "claude", "destinationAccount": "main", "destinationId": session, "cwd": str(self.cwd), "taskTitle": "Fix the bug"}
        (self.state / f"{key}.json").write_text(json.dumps(link))
        prompt = handoff.continuation_prompt(Path("/home/someone/with/a/long/home/directory/.local/state/omarchy/agent-handoff") / f"{key}.detailed.md")
        row = {"uuid": str(uuid.uuid4()), "type": "user", "cwd": str(self.cwd), "message": {"role": "user", "content": prompt}}
        (self.path.parent / f"{session}.jsonl").write_text(json.dumps(row) + "\n")
        with patch.object(handoff, "accounts", return_value=[dict(self.accounts[0], active=True)]), patch.object(handoff, "claude_activity", return_value={}):
            titles = {s["id"]: s["title"] for s in handoff.session_list()["sessions"]}
        self.assertEqual(titles[session], "Fix the bug")
        self.assertIn("Build the migration.", titles[self.session])

    def test_launcher_outlives_the_helper_and_reports_early_failure(self):
        marker = self.root / "finished"
        with patch.object(handoff, "LAUNCH_GRACE", 0.2):
            handoff.start_detached(["sh", "-c", 'sleep 0.6; touch "$1"', "_", str(marker)], str(self.cwd), None)
            self.assertFalse(marker.exists())
            with self.assertRaisesRegex(handoff.HandoffError, "no terminal"):
                handoff.start_detached(["sh", "-c", "echo no terminal >&2; exit 3"], str(self.cwd), None)
        deadline = time.time() + 5
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists())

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

    def test_all_three_modes_and_bounded_evidence(self):
        body = "large success output " * 400
        entries = [("User", "Build the migration. Do not change unrelated code."), ("Plan", "Inspect the schema, then verify the migration.")]
        entries.extend(("Command", f"cat file_{i}.txt\\nStatus: completed, exit: 0\\n{body} unique_marker_{i}") for i in range(90))
        entries.append(("Command", "pytest migration\\nStatus: failed, exit: 1\\nMissing fixture: unique_migration_failure"))
        entries.append(("User", "Stop at the plan until I approve it."))
        source = {"cwd": str(self.cwd), "branch": "", "entries": entries, "lastUser": entries[-1][1],
                  "revision": "fixture", "status": "rate_limit", "path": ""}
        with patch.object(handoff, "codex_evidence", return_value=source):
            preview = handoff.prepare("codex", str(uuid.uuid4()), "main", self.accounts)
        key = preview["key"]
        compact = handoff.document_path(key, "compact").read_text()
        detailed = handoff.document_path(key, "detailed").read_text()
        self.assertLessEqual(preview["variants"]["compact"]["tokens"], 4000)
        self.assertLessEqual(preview["variants"]["detailed"]["tokens"], 12000)
        self.assertIn("Do not change unrelated code.", compact)
        self.assertIn("Stop at the plan until I approve it.", compact)
        self.assertIn("unique_migration_failure", compact)
        self.assertIn("verify the migration", detailed)
        self.assertFalse(handoff.document_path(key, "full").exists())
        full_view = handoff.ensure_variant(key, "full")
        full = handoff.document_path(key, "full").read_text()
        self.assertGreater(full_view["tokens"], preview["variants"]["detailed"]["tokens"])
        self.assertIn("unique_marker_0", full)
        self.assertIn("unique_marker_89", full)
        result = handoff.packet.search_evidence(self.state, key, "unique_marker_0", 1000, handoff.packet.TokenCounter(self.state))
        self.assertIn("E3", result)
        retrieved = handoff.packet.search_evidence(self.state, key, "", 4000, handoff.packet.TokenCounter(self.state), event_ref="E3")
        self.assertIn("unique_marker_0", retrieved)
        self.assertEqual((self.state / f"{key}.sqlite").stat().st_mode & 0o777, 0o600)

    def test_protected_user_instructions_can_exceed_compact_budget(self):
        source = {"cwd": str(self.cwd), "branch": "", "entries": [("User", "First restriction. " * 600), ("User", "Second restriction. " * 600)], "lastUser": "Second restriction.", "revision": "fixture", "status": "rate_limit", "path": ""}
        with patch.object(handoff, "codex_evidence", return_value=source):
            preview = handoff.prepare("codex", str(uuid.uuid4()), "main", self.accounts)
        body = handoff.document_path(preview["key"], "compact").read_text()
        self.assertTrue(preview["variants"]["compact"]["overBudget"])
        self.assertIn("First restriction. " * 600, body)
        self.assertIn("Second restriction. " * 600, body)

    def test_incremental_handoff_retains_instructions_and_searches_earlier_evidence(self):
        self.path.write_text(self.path.read_text().split('{"partial":')[0])
        self.append("assistant", {"role": "assistant", "content": [{"type": "tool_use", "id": "extra", "name": "Bash", "input": {"command": "special_test --marker inherited_unique_log"}}]})
        self.append("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "extra", "is_error": True, "content": "inherited_unique_log: test failed"}]})
        with patch.object(handoff, "claude_activity", return_value={}), patch.object(handoff, "accounts", return_value=self.accounts), patch.object(handoff, "launch_terminal") as launch:
            first = handoff.prepare("claude", self.session, "main", self.accounts)
            handoff.transfer(first["key"], "codex", "main", "detailed")
            initial_prompt = launch.call_args.args[2]
            self.assertIn(str(handoff.document_path(first["key"], "detailed")), initial_prompt)
            self.assertNotIn("including any earlier handoff references", initial_prompt)
        source = {"cwd": str(self.cwd), "branch": "", "entries": [("User", initial_prompt), ("Assistant", "The schema inspection is finished."), ("Plan", "Update the plan with the new validation requirement."), ("User", "Run only the targeted test after approval.")], "lastUser": "Run only the targeted test after approval.", "revision": "fixture", "status": "rate_limit", "path": ""}
        with patch.object(handoff, "codex_evidence", return_value=source):
            second = handoff.prepare("codex", str(uuid.uuid4()), "main", self.accounts)
        self.assertTrue(second["incremental"])
        compact = handoff.document_path(second["key"], "compact").read_text()
        self.assertIn("Build the migration.", compact)
        self.assertIn("wait for approval.", compact)
        self.assertIn("Run only the targeted test after approval.", compact)
        self.assertIn("new validation requirement", compact)
        self.assertNotIn(initial_prompt, compact)
        inherited = handoff.packet.search_evidence(self.state, second["key"], "inherited_unique_log", 1000, handoff.packet.TokenCounter(self.state))
        self.assertIn("inherited_unique_log", inherited)
        self.assertIn(first["key"][:12], inherited)
        self.assertLessEqual(second["variants"]["compact"]["tokens"], 4000)
        own = handoff.packet.evidence_rows(self.state, second["key"])
        self.assertEqual(len(own), len(source["entries"]))

    def test_full_mode_uses_native_import_and_compact_checkpoint_when_available(self):
        with patch.object(handoff, "claude_activity", return_value={}), patch.object(handoff, "accounts", return_value=self.accounts), patch.object(handoff, "launch_terminal") as launch, patch.object(handoff, "native_import", return_value="native-thread"):
            preview = handoff.prepare("claude", self.session, "main", self.accounts)
            result = handoff.transfer(preview["key"], "codex", "main", "full")
        self.assertEqual(result["mode"], "native")
        self.assertEqual(launch.call_args.args[3], "native-thread")
        self.assertIn(str(handoff.document_path(preview["key"], "compact")), launch.call_args.args[2])
        self.assertFalse(handoff.document_path(preview["key"], "full").exists())

    def test_full_mode_portable_fallback_uses_full_document(self):
        source = {"cwd": str(self.cwd), "branch": "", "entries": [("User", "Complete the task."), ("Plan", "Run the tests.")], "lastUser": "Complete the task.", "revision": "fixture", "status": "rate_limit", "path": ""}
        with patch.object(handoff, "codex_evidence", return_value=source), patch.object(handoff, "accounts", return_value=self.accounts), patch.object(handoff, "launch_terminal") as launch:
            preview = handoff.prepare("codex", str(uuid.uuid4()), "main", self.accounts)
            result = handoff.transfer(preview["key"], "claude", "main", "full")
        self.assertEqual(result["mode"], "full")
        self.assertIn(str(handoff.document_path(preview["key"], "full")), launch.call_args.args[2])
        self.assertIn("Run the tests", handoff.document_path(preview["key"], "full").read_text())


if __name__ == "__main__":
    unittest.main()
