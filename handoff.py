#!/usr/bin/python3
"""Local session discovery, development context recovery and native CLI launch."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import context_packet as packet

STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "omarchy/agent-handoff"
PROVIDERS = ("claude", "codex")
MAX_TRANSCRIPT = 64 * 1024 * 1024
MAX_LINE = 8 * 1024 * 1024
MAX_SESSIONS = 60
UUID = re.compile(r"^[0-9a-f-]{36}$", re.I)
SECRET = re.compile(r"(?i)\b(authorization[\"']?\s*:\s*[\"']?(?:bearer\s+)?|(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|secret)[\"']?\s*[:=]\s*[\"']?)([^\s\"',;]{8,})")
TOKEN = re.compile(r"\b(?:sk-(?:ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b")


class HandoffError(Exception):
    pass


class BusySessionError(HandoffError):
    pass


def redacted(value, limit=6000):
    value = str(value or "")
    value = SECRET.sub(r"\1[redacted]", value)
    value = TOKEN.sub("[redacted]", value)
    value = re.sub(r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?-----END [^-\n]*PRIVATE KEY-----", "[redacted private key]", value, flags=re.S)
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)
    if len(value) > limit:
        return value[:limit] + "\n[excerpt truncated]"
    return value


def brief(value, limit=150):
    return " ".join(redacted(value, limit * 2).split())[:limit]


def json_text(value, limit=5000):
    return redacted(json.dumps(value, ensure_ascii=False), limit)


def read_json(path, default):
    try:
        if path.stat().st_size > MAX_TRANSCRIPT:
            return default
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def run(args, *, cwd=None, env=None, timeout=10, **kwargs):
    return subprocess.run(args, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True, **kwargs)


def private_state():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)


def write_private(path, value):
    private_state()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp.write(value)
        new = Path(tmp.name)
    try:
        new.replace(path)
    finally:
        new.unlink(missing_ok=True)


@contextlib.contextmanager
def locked(name):
    private_state()
    with (STATE / (name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def provider_env(provider, home):
    env = os.environ.copy()
    key = "CLAUDE_CONFIG_DIR" if provider == "claude" else "CODEX_HOME"
    env.pop(key, None)
    pin = f"OMARCHY_AGENT_{provider.upper()}_HOME"
    primary = Path.home() / ("." + provider)
    if Path(home) != primary:
        env[key] = str(home)
        env[pin] = str(home)
    else:
        env[pin] = ""
    return env


def accounts():
    result = []
    try:
        groups = json.loads(run(["omarchy-agent-account-state", "list"], timeout=6).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        groups = []
    for group in groups:
        provider = group.get("provider")
        if provider not in PROVIDERS:
            continue
        for account in group.get("accounts", []):
            home = Path(account.get("home") or Path.home() / ("." + provider))
            result.append({"provider": provider, "id": str(account["id"]), "label": brief(account.get("label") or "Main", 40), "home": str(home), "active": bool(account.get("active")), "signedIn": bool(account.get("signedIn"))})
    for provider in PROVIDERS:
        if not any(a["provider"] == provider for a in result) and shutil.which(provider):
            result.append({"provider": provider, "id": "main", "label": "Main", "home": str(Path.home() / ("." + provider)), "active": True, "signedIn": None})
    return result


def account_for(all_accounts, provider, account_id):
    for account in all_accounts:
        if account["provider"] == provider and account["id"] == account_id:
            return account
    raise HandoffError("The selected account is no longer available. Refresh the session list.")


class CodexRPC:
    """Short-lived stdio client. No turns are started by this helper."""
    def __init__(self, home, cwd=None):
        self.home = home
        self.cwd = cwd
        self.messages = queue.Queue()
        self.notifications = []
        self.sequence = 0

    def __enter__(self):
        self.process = subprocess.Popen(["codex", "app-server"], cwd=self.cwd, env=provider_env("codex", self.home), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
        threading.Thread(target=self.read, daemon=True).start()
        try:
            self.request("initialize", {"clientInfo": {"name": "omarchy-agent-handoff", "version": "1.0.0"}, "capabilities": {"experimentalApi": True}})
            self.send({"method": "initialized"})
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.process.stdout:
            self.process.stdout.close()

    def read(self):
        try:
            for line in self.process.stdout:
                if len(line) > MAX_TRANSCRIPT:
                    self.messages.put({"__error": "Codex returned an oversized response"})
                    break
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            self.messages.put({"__error": "Codex app-server closed"})

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def receive(self, deadline):
        try:
            message = self.messages.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty as error:
            raise HandoffError("Codex app-server timed out.") from error
        if "__error" in message:
            raise HandoffError(message["__error"])
        return message

    def request(self, method, params, timeout=15):
        self.sequence += 1
        request_id = self.sequence
        self.send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            message = self.receive(deadline)
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise HandoffError(f"{method} failed: {brief(message['error'].get('message'), 250)}")
                return message.get("result", {})
            if "id" in message and "method" in message:
                self.send({"id": message["id"], "error": {"code": -32601, "message": "Interaction unavailable during local history read"}})
            elif "method" in message:
                self.notifications.append(message)

    def wait_notification(self, method, import_id, timeout=45):
        deadline = time.monotonic() + timeout
        while True:
            for notice in self.notifications:
                if notice.get("method") == method and notice.get("params", {}).get("importId") == import_id:
                    self.notifications.remove(notice)
                    return notice["params"]
            self.notifications.append(self.receive(deadline))


def transcript_records(path, digest=None):
    if not path.is_file():
        raise HandoffError("The session transcript is missing.")
    if path.stat().st_size > MAX_TRANSCRIPT:
        raise HandoffError("This session is over 64 MiB. Select a smaller or compacted session.")
    total = 0
    with path.open("rb") as stream:
        while raw := stream.readline(MAX_LINE + 1):
            total += len(raw)
            if digest is not None:
                digest.update(raw)
            if total > MAX_TRANSCRIPT:
                raise HandoffError("This session grew beyond the 64 MiB preview limit.")
            if len(raw) > MAX_LINE:
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(MAX_LINE + 1)
                    total += len(raw)
                    if digest is not None:
                        digest.update(raw)
                    if total > MAX_TRANSCRIPT:
                        raise HandoffError("This session grew beyond the 64 MiB preview limit.")
                continue
            try:
                item = json.loads(raw)
                if isinstance(item, dict):
                    yield item
            except (ValueError, UnicodeError):
                continue


def blocks(message):
    content = message.get("content", [])
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


LAUNCH_GRACE = 1.5
SHELL_ECHO = ("<bash-input>", "<bash-stdout>", "<bash-stderr>")


def claude_prompt(item):
    if item.get("type") != "user" or item.get("isMeta") or item.get("isSidechain") or item.get("isCompactSummary"):
        return ""
    text = "\n".join(str(b.get("text", "")) for b in blocks(item.get("message", {})) if b.get("type") == "text")
    if text.lstrip().startswith(("<local-command-", "<command-name>", "<task-notification>", *SHELL_ECHO)):
        return ""
    return text


def claude_activity(account):
    try:
        result = run(["claude", "agents", "--json", "--all"], env=provider_env("claude", account["home"]), timeout=5)
        return {x["sessionId"]: x for x in json.loads(result.stdout) if x.get("sessionId")}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def claude_failure_status(path):
    """Inspect only the tail of a saved session for its latest API response."""
    with path.open("rb") as stream:
        offset = max(0, path.stat().st_size - 512 * 1024)
        stream.seek(offset)
        if offset:
            stream.readline()
        last = None
        for raw in stream:
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if record.get("type") == "assistant" and not record.get("isSidechain"):
                last = record
        if last and last.get("isApiErrorMessage"):
            return "rate_limit" if last.get("error") == "rate_limit" else "failed"
    return None


def claude_sessions(account, events):
    directory = Path(account["home"]) / "projects"
    if not directory.is_dir():
        return []
    recent = sorted(directory.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)[:MAX_SESSIONS]
    activities = claude_activity(account)
    sessions = []
    for path in recent:
        if not UUID.fullmatch(path.stem):
            continue
        try:
            info = {"cwd": "", "title": "", "branch": ""}
            with path.open("rb") as stream:
                for _ in range(100):
                    line = stream.readline(MAX_LINE + 1)
                    if not line or len(line) > MAX_LINE:
                        break
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not record.get("isSidechain"):
                        info["cwd"] = record.get("cwd") or info["cwd"]
                        info["branch"] = record.get("gitBranch") or info["branch"]
                        info["title"] = info["title"] or claude_prompt(record)
                    if info["cwd"] and info["title"]:
                        break
            if not info["cwd"]:
                continue
            live = activities.get(path.stem, {})
            modified = int(path.stat().st_mtime * 1000)
            event = events.get("claude:" + path.stem, {})
            status = live.get("state") or "unknown"
            if status != "working":
                status = claude_failure_status(path) or status
            if event.get("at", 0) + 3000 >= modified and event.get("error") == "rate_limit":
                status = "rate_limit"
            sessions.append({"provider": "claude", "id": path.stem, "account": account["id"], "cwd": info["cwd"], "title": brief(live.get("name") or info["title"] or "Claude session"), "branch": brief(info["branch"], 80), "updated": modified, "status": status, "path": str(path.resolve()), "handoffKey": next(iter(packet.HANDOFF_PATH.findall(info["title"])), "") if packet.is_startup(info["title"]) else ""})
        except (OSError, ValueError, TypeError):
            continue
    return sessions


def codex_sessions(account):
    with CodexRPC(account["home"]) as rpc:
        response = rpc.request("thread/list", {"limit": MAX_SESSIONS, "sortKey": "updated_at", "sortDirection": "desc", "currentAccountOnly": False})
        threads = response.get("data", [])
        # Read the persisted latest turn for the most recently active threads.
        # A standalone app-server cannot observe every other live client's state.
        for thread in threads[:12]:
            if thread.get("parentThreadId") or thread.get("ephemeral"):
                continue
            try:
                page = rpc.request("thread/turns/list", {"threadId": thread["id"], "limit": 1, "itemsView": "notLoaded"}, timeout=3)
                latest = next(iter(page.get("data", [])), {})
                if latest.get("status") == "failed":
                    error = (latest.get("error") or {}).get("codexErrorInfo")
                    thread["handoffStatus"] = "rate_limit" if "usageLimitExceeded" in json.dumps(error) else "failed"
            except HandoffError:
                continue
    result = []
    for thread in threads:
        if thread.get("parentThreadId") or thread.get("ephemeral") or not thread.get("cwd"):
            continue
        status = (thread.get("status") or {}).get("type", "unknown")
        result.append({"provider": "codex", "id": thread["id"], "account": account["id"], "cwd": thread["cwd"], "title": brief(thread.get("name") or thread.get("preview") or "Codex session"), "branch": brief((thread.get("gitInfo") or {}).get("branch"), 80), "updated": int(thread.get("updatedAt", 0) * 1000), "status": thread.get("handoffStatus") or {"active": "working", "idle": "done", "systemError": "failed"}.get(status, "unknown"), "handoffKey": next(iter(packet.HANDOFF_PATH.findall(thread.get("preview") or "")), "")})
    return result


def session_list(all_accounts=None):
    all_accounts = all_accounts if all_accounts is not None else accounts()
    events = read_json(STATE / "events.json", {})
    errors, sessions, seen = [], [], set()
    for account in sorted(all_accounts, key=lambda a: not a["active"]):
        try:
            found = claude_sessions(account, events) if account["provider"] == "claude" else codex_sessions(account)
            for session in found:
                key = (session["provider"], session.get("path") or session["id"])
                if key not in seen:
                    sessions.append(session)
                    seen.add(key)
        except (OSError, ValueError, HandoffError, subprocess.SubprocessError) as error:
            errors.append(f"{account['provider']}: {brief(error, 200)}")
    sessions.sort(key=lambda s: (s["status"] == "rate_limit", s["updated"]), reverse=True)
    for session in sessions:
        session["project"] = Path(session["cwd"]).name or session["cwd"]
        session["title"] = brief(session["title"])
        key = session.pop("handoffKey", "")
        if key:
            link = read_json(STATE / f"{key}.json", None)
            if link and link.get("taskTitle") and session["title"].startswith(packet.STARTUP_PREFIX.strip()):
                session["title"] = brief(link["taskTitle"])
            if link and link.get("launched") and link.get("destination") == session["provider"] and link.get("destinationId") in (None, "", session["id"]) and link.get("destinationAccount") == session["account"] and Path(link.get("cwd", "")).resolve() == Path(session["cwd"]).resolve():
                if not link.get("destinationId"):
                    with locked("lineage"):
                        link["destinationId"] = session["id"]
                        write_private(STATE / f"{key}.json", json.dumps(link))
    return {"sessions": sessions[:MAX_SESSIONS], "accounts": [{k: v for k, v in a.items() if k != "home"} for a in all_accounts], "warnings": errors, "generatedAt": int(time.time() * 1000)}


def find_claude(account, session_id):
    if not UUID.fullmatch(session_id):
        raise HandoffError("Invalid Claude session identifier.")
    root = Path(account["home"]) / "projects"
    matches = list(root.glob(f"*/{session_id}.jsonl"))
    if len(matches) != 1:
        raise HandoffError("The selected Claude transcript could not be uniquely located.")
    path = matches[0].resolve()
    if not path.is_relative_to(root.resolve()):
        raise HandoffError("Transcript is outside the configured Claude project directory.")
    return path


def evidence(kind, text):
    return (kind, redacted(text, 12_000 if kind == "User" else 6500))


def claude_record_evidence(item, tools):
    entries = []
    message = item.get("message") or {}
    prompt = claude_prompt(item)
    if prompt:
        entries.append(evidence("User", prompt))
    elif item.get("type") == "user" and item.get("isCompactSummary"):
        text = "\n".join(str(b.get("text", "")) for b in blocks(message) if b.get("type") == "text")
        entries.append(evidence("Compaction summary", text))
    elif item.get("type") == "user" and not item.get("isMeta"):
        # Commands the user ran with "!" are evidence, never instructions.
        text = "\n".join(str(b.get("text", "")) for b in blocks(message) if b.get("type") == "text")
        if text.lstrip().startswith(SHELL_ECHO):
            entries.append(evidence("Command", text))
    if item.get("type") == "assistant":
        if item.get("isApiErrorMessage"):
            entries.append(evidence("Turn failure", str(item.get("error") or "API error")))
        for block in blocks(message):
            kind = block.get("type")
            if kind == "text" and block.get("text"):
                entries.append(evidence("Assistant", block["text"]))
            elif kind == "tool_use":
                name = block.get("name", "tool")
                tools[block.get("id")] = name
                tool_input = block.get("input", {})
                entries.append(evidence("Tool call", name + " " + json_text(tool_input)))
    if item.get("type") == "user":
        for block in blocks(message):
            if block.get("type") == "tool_result":
                status = "error" if block.get("is_error") else "returned"
                name = tools.get(block.get("tool_use_id"), "tool")
                entries.append(evidence("Tool result", f"{name} ({status})\n" + json_text(block.get("content"))))
    if item.get("type") == "attachment":
        attachment = item.get("attachment") or {}
        attachment_type = attachment.get("type")
        if attachment_type == "queued_command" and attachment.get("humanTurn"):
            prompt = attachment.get("prompt")
            if isinstance(prompt, list):
                prompt = "\n".join(str(part.get("text", "")) for part in prompt if isinstance(part, dict) and part.get("type") == "text")
            if isinstance(prompt, str) and prompt.strip():
                entries.append(evidence("User", prompt))
        elif attachment_type == "plan_file_reference" and attachment.get("planContent"):
            entries.append(evidence("Plan", attachment["planContent"]))
        elif attachment_type in ("queued_command", "plan_mode", "plan_mode_exit", "task_reminder", "task_status"):
            entries.append(evidence("Task evidence", json_text(attachment)))
    return entries


def hash_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def claude_evidence(path):
    # Keep bounded evidence and ancestry, rather than retaining full parsed
    # transcripts (including large tool results and file payloads) in memory.
    digest = hashlib.sha256()
    root_records, tools = [], {}
    for item in transcript_records(path, digest):
        if item.get("isSidechain"):
            continue
        compact = {k: item.get(k) for k in ("uuid", "parentUuid", "type", "cwd", "gitBranch")}
        compact["entries"] = claude_record_evidence(item, tools)
        root_records.append(compact)
    if not root_records:
        raise HandoffError("No readable messages in this session.")
    by_id = {r["uuid"]: r for r in root_records if r.get("uuid")}
    leaf = next((r for r in reversed(root_records) if r.get("uuid") and r.get("type") in ("user", "assistant", "system", "attachment")), None)
    chain, seen = [], set()
    while leaf and leaf.get("uuid") not in seen:
        seen.add(leaf.get("uuid"))
        chain.append(leaf)
        leaf = by_id.get(leaf.get("parentUuid"))
    if len(chain) > 1 and any(kind == "User" for row in chain for kind, _ in row["entries"]):
        selected = reversed(chain)
    else:
        selected = root_records
    entries, cwd, branch, last_user = [], "", "", ""
    for item in selected:
        cwd = item.get("cwd") or cwd
        branch = item.get("gitBranch") or branch
        for kind, value in item["entries"]:
            if kind == "User":
                last_user = value
            entries.append((kind, value))
    if not cwd:
        raise HandoffError("The Claude transcript has no working directory.")
    return {"cwd": cwd, "branch": branch, "entries": entries, "lastUser": last_user, "revision": digest.hexdigest(), "path": str(path), "status": "unknown"}


def codex_item(item):
    kind = item.get("type")
    if kind == "userMessage":
        parts = [str(c.get("text", "")) for c in item.get("content", []) if c.get("type") == "text"]
        return evidence("User", "\n".join(parts))
    if kind in ("agentMessage", "plan"):
        return evidence("Assistant" if kind == "agentMessage" else "Plan", item.get("text"))
    if kind == "reasoning" and item.get("summary"):
        return evidence("Reasoning summary", "\n".join(str(s) for s in item["summary"]))
    if kind == "commandExecution":
        return evidence("Command", f"{item.get('command')}\nStatus: {item.get('status')}, exit: {item.get('exitCode', 'unknown')}\n{item.get('aggregatedOutput') or ''}")
    if kind == "fileChange":
        return evidence("File changes", json_text({"status": item.get("status"), "files": [{"path": c.get("path"), "kind": c.get("kind")} for c in item.get("changes", [])]}))
    if kind in ("mcpToolCall", "dynamicToolCall", "collabAgentToolCall", "functionCallOutput"):
        return evidence("Tool evidence", json_text({k: v for k, v in item.items() if k not in ("id", "image", "contentItems")}))
    if kind == "contextCompaction":
        return evidence("Context compaction", "Codex compacted its active context.")
    return None


def codex_evidence(account, session_id):
    with CodexRPC(account["home"]) as rpc:
        thread = rpc.request("thread/read", {"threadId": session_id})["thread"]
        cursor, latest = None, None
        compact_turns, seen = [], set()
        digest = hashlib.sha256(str(thread.get("updatedAt")).encode())
        retained_chars = 0
        truncated = False
        # Process and release each page. Limit retained tool evidence while
        # continuing to recover earlier user prompts and plans.
        for _ in range(30):
            params = {"threadId": session_id, "limit": 10, "sortDirection": "desc", "itemsView": "full"}
            if cursor:
                params["cursor"] = cursor
            page = rpc.request("thread/turns/list", params)
            for turn in page.get("data", []):
                if turn.get("id") in seen:
                    continue
                seen.add(turn.get("id"))
                if latest is None:
                    latest = {"status": turn.get("status"), "error": turn.get("error")}
                digest.update(json.dumps(turn, sort_keys=True).encode())
                entries = []
                for item in turn.get("items", []):
                    entry = codex_item(item)
                    if not entry or not entry[1]:
                        continue
                    if retained_chars >= 4 * 1024 * 1024 and entry[0] not in ("User", "Plan"):
                        truncated = True
                        continue
                    retained_chars += len(entry[1])
                    entries.append(entry)
                if turn.get("error"):
                    entries.append(evidence("Turn failure", json_text(turn["error"])))
                compact_turns.append(entries)
            cursor = page.get("nextCursor")
            del page
            if not cursor:
                break
        entries = [entry for turn in reversed(compact_turns) for entry in turn]
        last_user = next((value for kind, value in reversed(entries) if kind == "User"), "")
        latest = latest or {}
        error = latest.get("error") or {}
        status = (thread.get("status") or {}).get("type", "unknown")
        if latest.get("status") == "failed":
            status = "rate_limit" if "usageLimitExceeded" in json.dumps(error.get("codexErrorInfo")) else "failed"
        elif status == "active":
            status = "working"
        return {"cwd": thread["cwd"], "branch": (thread.get("gitInfo") or {}).get("branch", ""), "entries": entries, "lastUser": last_user, "revision": digest.hexdigest(), "status": status, "truncated": bool(cursor) or truncated, "path": thread.get("path") or ""}


def git_snapshot(cwd):
    if not Path(cwd).is_dir():
        raise HandoffError("The original working directory no longer exists.")
    def git(*args):
        return run(["git", "-C", cwd, *args], timeout=8)
    root = git("rev-parse", "--show-toplevel")
    if root.returncode:
        return {"root": cwd, "branch": "", "head": "", "status": "", "diffstat": "", "git": False}
    branch = git("branch", "--show-current").stdout.strip()
    head = git("rev-parse", "HEAD").stdout.strip()
    status = git("status", "--porcelain=v1", "--untracked-files=normal")
    diffstat = git("diff", "--stat", "HEAD", "--")
    paths = git("status", "--porcelain=v1", "-z", "--untracked-files=all").stdout.split("\0")
    fingerprint = hashlib.sha256(status.stdout.encode())
    for item in paths:
        if not item:
            continue
        name = item[3:] if len(item) > 2 and item[2] == " " else item
        try:
            info = (Path(root.stdout.strip()) / name).lstat()
            fingerprint.update(f"{name}:{info.st_size}:{info.st_mtime_ns}".encode())
        except OSError:
            fingerprint.update(name.encode())
    return {
        "root": root.stdout.strip(), "branch": branch or "(detached HEAD)", "head": head,
        "status": redacted(status.stdout, 18_000), "diffstat": redacted(diffstat.stdout, 8000),
        "fingerprint": fingerprint.hexdigest(), "git": True,
    }


def context_document(provider, session_id, source, snapshot):
    """Build a compact checkpoint from an in-memory source (also used by tests)."""
    metadata = {"provider": provider, "id": session_id, "cwd": source["cwd"], "sourceBranch": source.get("branch", ""), "status": source["status"], "truncated": source.get("truncated", False)}
    events = [packet.Evidence("preview", i, kind, text) for i, (kind, text) in enumerate(source["entries"], 1)]
    return packet.build_checkpoint("preview", metadata, snapshot, events, "compact", packet.TokenCounter(STATE))[0]


def mode_name(mode):
    return {"focused": "compact", "native": "full"}.get(mode, mode)


def document_path(key, mode):
    mode = mode_name(mode)
    if not packet.KEY_PATTERN.fullmatch(key) or mode not in packet.MODES:
        raise HandoffError("Invalid handoff mode or identifier.")
    suffix = "" if mode == "compact" else "." + mode
    return STATE / f"{key}{suffix}.md"


def summarize_variant(document, counter, over_budget=False):
    excerpt = document[:12000]
    if len(document) > len(excerpt):
        excerpt += "\n[Preview truncated. Copy handoff to read the complete prepared document.]"
    return {"tokens": counter.count(document), "countMethod": counter.method, "overBudget": over_budget, "excerpt": excerpt}


def stored_variant(view):
    return {key: value for key, value in view.items() if key != "excerpt"}


def prepare_variants(key, metadata, source):
    counter = packet.TokenCounter(STATE)
    private_state()
    own = packet.write_index(STATE, key, source["entries"])
    inherited = packet.inherited_checkpoint(STATE, metadata["predecessors"])
    combined = packet.unique_events(inherited + own)
    variants, checkpoint = {}, []
    for mode in ("compact", "detailed"):
        document, selected, over_budget = packet.build_checkpoint(key, metadata, metadata["snapshot"], combined, mode, counter)
        write_private(document_path(key, mode), document)
        variants[mode] = summarize_variant(document, counter, over_budget)
        checkpoint.extend(selected)
    metadata["checkpoint"] = [event.record() for event in packet.unique_events(checkpoint)]
    metadata["variants"] = {mode: stored_variant(view) for mode, view in variants.items()}
    metadata["taskTitle"] = brief(next((event.text for event in combined if event.kind == "User"), ""))
    return variants, packet.meaningful_latest(combined), len(own)


def ensure_variant(key, mode):
    mode = mode_name(mode)
    path = document_path(key, mode)
    with locked("packet-" + key):
        metadata = load_prepared(key)
        counter = packet.TokenCounter(STATE)
        if path.is_file():
            document = path.read_text()
            recorded = metadata.get("variants", {}).get(mode, {})
            return summarize_variant(document, counter, recorded.get("overBudget", False))
        if mode != "full" or not (STATE / f"{key}.sqlite").is_file():
            raise HandoffError("Refresh this preview to prepare the selected handoff mode.")
        origins = packet.lineage(STATE, [key])
        events = (event for origin in origins for event in packet.iter_evidence_rows(STATE, origin, newest=True))
        protected = packet.inherited_checkpoint(STATE, [key])
        document = packet.build_full(key, metadata, metadata["snapshot"], events, protected, counter)
        write_private(path, document)
        view = summarize_variant(document, counter)
        metadata.setdefault("variants", {})[mode] = stored_variant(view)
        write_private(STATE / f"{key}.json", json.dumps(metadata))
        return view


def prepare(provider, session_id, source_account, all_accounts):
    account = account_for(all_accounts, provider, source_account)
    if provider == "claude":
        path = find_claude(account, session_id)
        source = claude_evidence(path)
        live = claude_activity(account).get(session_id, {})
        source["status"] = live.get("state") or "unknown"
        if source["status"] != "working":
            source["status"] = claude_failure_status(path) or source["status"]
        event = read_json(STATE / "events.json", {}).get("claude:" + session_id, {})
        if event.get("at", 0) + 3000 >= path.stat().st_mtime * 1000 and event.get("error") == "rate_limit":
            source["status"] = "rate_limit"
    else:
        source = codex_evidence(account, session_id)
    snapshot = git_snapshot(source["cwd"])
    key = uuid.uuid4().hex
    predecessors = packet.prior_keys(STATE, source["entries"], provider, session_id, source_account, source["cwd"])
    metadata = {
        "provider": provider, "id": session_id, "account": source_account, "revision": source["revision"],
        "cwd": source["cwd"], "path": source.get("path", ""), "snapshot": snapshot, "status": source["status"],
        "sourceBranch": source.get("branch") or "", "truncated": bool(source.get("truncated")),
        "created": time.time(), "predecessors": predecessors, "formatVersion": 2,
    }
    try:
        variants, latest, count = prepare_variants(key, metadata, source)
        write_private(STATE / f"{key}.json", json.dumps(metadata))
    except Exception:
        for mode in packet.MODES:
            document_path(key, mode).unlink(missing_ok=True)
        (STATE / f"{key}.sqlite").unlink(missing_ok=True)
        raise
    return {
        "key": key, "cwd": source["cwd"], "branch": snapshot["branch"], "sourceBranch": source.get("branch") or "",
        "status": source["status"], "changes": snapshot["status"],
        "latest": redacted(latest, 8000), "variants": variants, "excerpt": variants["compact"]["excerpt"],
        "entries": count, "incremental": bool(predecessors),
        "native": provider == "claude" and Path(source.get("path", "")).is_relative_to(Path.home() / ".claude/projects"),
    }


def load_prepared(key):
    if not re.fullmatch(r"[a-f0-9]{32}", key):
        raise HandoffError("Invalid handoff identifier.")
    metadata = read_json(STATE / f"{key}.json", None)
    if not metadata or not (STATE / f"{key}.md").is_file():
        raise HandoffError("The handoff preview is no longer available.")
    return metadata


def native_import(metadata, target):
    source = Path(metadata["path"]).resolve()
    if not source.is_relative_to((Path.home() / ".claude/projects").resolve()):
        raise HandoffError("Native import only supports the primary Claude project directory.")
    revision = metadata["revision"]
    ledger = Path(target["home"]) / "external_agent_session_imports.json"
    def lookup():
        records = read_json(ledger, {}).get("records", [])
        return next((r.get("imported_thread_id") for r in reversed(records) if r.get("source_path") == str(source) and r.get("content_sha256") == revision), None)
    with CodexRPC(target["home"], metadata["cwd"]) as rpc:
        thread_id = lookup()
        if not thread_id:
            answer = rpc.request("externalAgentConfig/import", {"migrationItems": [{"itemType": "SESSIONS", "description": "Import selected Claude session", "cwd": None, "details": {"sessions": [{"path": str(source), "cwd": metadata["cwd"], "title": None}]}}]})
            completed = rpc.wait_notification("externalAgentConfig/import/completed", answer.get("importId"))
            if any(group.get("failures") for group in completed.get("itemTypeResults", [])):
                raise HandoffError("Codex reported a session import failure.")
            thread_id = lookup()
        if not thread_id:
            raise HandoffError("Codex did not produce a new thread for this transcript revision.")
        thread = rpc.request("thread/read", {"threadId": thread_id})["thread"]
        if (thread.get("status") or {}).get("type") == "active":
            raise BusySessionError("The previously imported Codex thread is active. Reopen or pause that session first.")
        if Path(thread["cwd"]).resolve() != Path(metadata["cwd"]).resolve():
            raise HandoffError("Imported thread has an unexpected working directory.")
        return thread_id


def start_detached(command, cwd, env):
    """Start a terminal launcher, reporting only an immediate failure.

    The launcher becomes the terminal and lives as long as its window, so waiting
    on it with a timeout would kill the agent that was just opened. It calls
    setsid itself; a new session here would make that fork and hide failures.
    """
    with tempfile.TemporaryFile("w+", errors="replace") as errors:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors)
        try:
            code = process.wait(LAUNCH_GRACE)
        except subprocess.TimeoutExpired:
            return
        if code:
            errors.seek(0)
            raise HandoffError(f"The terminal could not be opened: {brief(errors.read(4000), 120)}")


def launch_terminal(target, cwd, prompt=None, session_id=None):
    if not Path(cwd).is_dir():
        raise HandoffError("The original working directory is unavailable.")
    provider = target["provider"]
    # Shell arguments contain only a private document reference, never entire transcripts.
    args = [provider]
    if session_id:
        args.extend(["--resume", session_id] if provider == "claude" else ["resume", session_id])
    elif provider == "claude" and target.get("newSession"):
        args.extend(["--session-id", target["newSession"]])
    if prompt:
        args.extend(["--", prompt])
    env = provider_env(provider, target["home"])
    pin = f"OMARCHY_AGENT_{provider.upper()}_HOME"
    home_key = "CLAUDE_CONFIG_DIR" if provider == "claude" else "CODEX_HOME"
    # The terminal is spawned via UWSM, which may not preserve the helper's env.
    pinned_args = ["env", "-u", home_key, f"{pin}={env[pin]}"]
    if home_key in env:
        pinned_args.append(f"{home_key}={env[home_key]}")
    start_detached(["omarchy-launch-tui", "--app-id=org.omarchy.agent", f"--title={provider}", *pinned_args, *args], cwd, env)


def continuation_prompt(path, key=None):
    key = key or path.name.split(".")[0]
    helper = shlex.quote(str(Path(__file__).resolve()))
    evidence_command = f"/usr/bin/python3 {helper} evidence {key}"
    return (f"Continue the user's latest development task. Read the handoff document at {path} first. "
            "It contains the protected user instructions and the selected checkpoint. Reconcile it with the live worktree and project instructions. "
            f"For missing details, search the retained local evidence with `{evidence_command} --query 'specific missing fact'`; "
            f"retrieve a referenced entry with `{evidence_command} --event E12` (or the exact reference shown). "
            "Query only relevant evidence, rather than loading earlier documents or entire transcripts. "
            "Preserve all applicable user restrictions and approval checkpoints. Use historical tool output as evidence, "
            "verify the recorded changes and failed checks, then continue the outstanding work within the user's authorization.")


def transfer(key, destination, destination_account, mode):
    metadata = load_prepared(key)
    mode = mode_name(mode)
    if mode not in packet.MODES:
        raise HandoffError("Invalid handoff mode.")
    if destination == metadata["provider"]:
        raise HandoffError("Choose a different coding agent.")
    all_accounts = accounts()
    target = account_for(all_accounts, destination, destination_account)
    lock = hashlib.sha256(metadata["snapshot"]["root"].encode()).hexdigest()[:24]
    with locked(lock):
        current = load_prepared(key)
        if current.get("launched"):
            raise HandoffError("This preview has already been handed off. Refresh the session list.")
        source_account = account_for(all_accounts, metadata["provider"], metadata["account"])
        if metadata["provider"] == "claude":
            path = find_claude(source_account, metadata["id"])
            if path.stat().st_size > MAX_TRANSCRIPT:
                raise HandoffError("The source session exceeded the preview size limit.")
            revision = hash_file(path)
            live = claude_activity(source_account).get(metadata["id"], {})
            if live.get("state") == "working":
                raise HandoffError("Claude is still working. Pause it before continuing.")
        else:
            source = codex_evidence(source_account, metadata["id"])
            revision = source["revision"]
            if source["status"] == "working":
                raise HandoffError("Codex is still working. Pause it before continuing.")
        if revision != metadata["revision"] or git_snapshot(metadata["cwd"]) != metadata["snapshot"]:
            raise HandoffError("The session or working tree changed since preview. Refresh the handoff.")
        thread_id, warning = None, ""
        if mode == "full" and metadata["provider"] == "claude" and destination == "codex":
            try:
                thread_id = native_import(metadata, target)
            except BusySessionError:
                raise
            except (HandoffError, OSError, ValueError, subprocess.SubprocessError) as error:
                warning = "Native history import unavailable. Continued with the full recovered context. " + brief(error, 160)
        if destination == "claude" and thread_id is None:
            target = dict(target, newSession=str(uuid.uuid4()))
        selected_mode = "compact" if thread_id else mode
        if metadata.get("formatVersion") == 2:
            path = document_path(key, selected_mode)
            if not path.is_file():
                ensure_variant(key, selected_mode)
                metadata = load_prepared(key)
        else:
            # Pre-upgrade prepared documents continue to work through the old CLI modes.
            path = document_path(key, "compact")
        launch_terminal(target, metadata["cwd"], continuation_prompt(path, key), thread_id)
        metadata.update({"launched": True, "destination": destination, "destinationAccount": destination_account, "destinationId": thread_id or target.get("newSession"), "mode": "native" if thread_id else mode, "launchedAt": time.time()})
        write_private(STATE / f"{key}.json", json.dumps(metadata))
        with locked("events"):
            events = read_json(STATE / "events.json", {})
            if events.pop(metadata["provider"] + ":" + metadata["id"], None) is not None:
                write_private(STATE / "events.json", json.dumps(events))
        return {"ok": True, "warning": warning, "sessionId": thread_id or target.get("newSession", ""), "mode": metadata["mode"]}


def open_source(provider, session_id, account_id):
    account = account_for(accounts(), provider, account_id)
    if provider == "claude":
        source = claude_evidence(find_claude(account, session_id))
    else:
        with CodexRPC(account["home"]) as rpc:
            source = rpc.request("thread/read", {"threadId": session_id})["thread"]
    launch_terminal(account, source["cwd"], session_id=session_id)
    return {"ok": True}


def hook_event(data):
    if not isinstance(data, dict) or data.get("hook_event_name") != "StopFailure" or data.get("error") != "rate_limit":
        return
    session_id = str(data.get("session_id", ""))
    if not UUID.fullmatch(session_id):
        return
    with locked("events"):
        events = read_json(STATE / "events.json", {})
        key = "claude:" + session_id
        at = int(time.time() * 1000)
        previous = events.get(key, {}).get("at", 0)
        events[key] = {"error": "rate_limit", "at": at}
        events = dict(sorted(events.items(), key=lambda pair: pair[1].get("at", 0), reverse=True)[:100])
        write_private(STATE / "events.json", json.dumps(events))
    if at - previous > 60_000:
        subprocess.Popen(["omarchy-notification-send", "Agent Handoff", "Claude Code reached a usage limit. Open Agent Handoff to continue."], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("list")
    for action in ("preview", "open"):
        cmd = subs.add_parser(action)
        cmd.add_argument("provider", choices=PROVIDERS)
        cmd.add_argument("session")
        cmd.add_argument("account")
    cmd = subs.add_parser("continue")
    cmd.add_argument("key")
    cmd.add_argument("destination", choices=PROVIDERS)
    cmd.add_argument("account")
    cmd.add_argument("mode", choices=(*packet.MODES, "native", "focused"))
    cmd = subs.add_parser("copy")
    cmd.add_argument("key")
    cmd.add_argument("mode", nargs="?", default="compact", choices=(*packet.MODES, "native", "focused"))
    cmd = subs.add_parser("variant")
    cmd.add_argument("key")
    cmd.add_argument("mode", choices=packet.MODES)
    cmd = subs.add_parser("evidence", help="Retrieve bounded source evidence from an existing handoff")
    cmd.add_argument("key")
    query = cmd.add_mutually_exclusive_group(required=True)
    query.add_argument("--query")
    query.add_argument("--event")
    cmd.add_argument("--max-tokens", type=int, default=1600)
    cmd.add_argument("--limit", type=int, default=6)
    subs.add_parser("hook")
    subs.add_parser("discard-previews", help="Remove unlaunched handoff previews only")
    args = parser.parse_args()
    try:
        if args.action == "hook":
            hook_event(json.loads(sys.stdin.read(65536)))
            return
        if args.action == "evidence":
            load_prepared(args.key)
            result = packet.search_evidence(STATE, args.key, args.query or "", max(200, min(4000, args.max_tokens)), packet.TokenCounter(STATE), max(1, min(12, args.limit)), args.event)
            print(result)
            return
        if args.action == "discard-previews":
            removed = 0
            for path in STATE.glob("*.json"):
                if not re.fullmatch(r"[a-f0-9]{32}", path.stem):
                    continue
                value = read_json(path, {})
                if value and not value.get("launched"):
                    with locked(hashlib.sha256(value["snapshot"]["root"].encode()).hexdigest()[:24]):
                        if not read_json(path, {}).get("launched"):
                            for mode in packet.MODES:
                                document_path(path.stem, mode).unlink(missing_ok=True)
                            (STATE / f"{path.stem}.sqlite").unlink(missing_ok=True)
                            path.unlink(missing_ok=True)
                            removed += 1
            result = {"removed": removed}
        elif args.action == "list":
            result = session_list()
            write_private(STATE / "list-cache.json", json.dumps(result, ensure_ascii=False))
        elif args.action == "preview":
            result = prepare(args.provider, args.session, args.account, accounts())
        elif args.action == "variant":
            result = {"mode": args.mode, "view": ensure_variant(args.key, args.mode)}
        elif args.action == "continue":
            result = transfer(args.key, args.destination, args.account, args.mode)
        elif args.action == "open":
            result = open_source(args.provider, args.session, args.account)
        else:
            load_prepared(args.key)
            path = document_path(args.key, args.mode)
            if not path.is_file():
                ensure_variant(args.key, args.mode)
            proc = subprocess.run(["wl-copy", "--type", "text/plain"], input=path.read_text(), text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            if proc.returncode:
                raise HandoffError("Could not copy the handoff.")
            result = {"ok": True}
        print(json.dumps(result, ensure_ascii=False))
    except (HandoffError, OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as error:
        if args.action == "hook":
            return
        print(json.dumps({"error": redacted(str(error), 350)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
