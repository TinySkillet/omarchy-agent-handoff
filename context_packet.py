"""Token-budgeted development checkpoints and local, read-only evidence retrieval."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

TARGETS = {"compact": 4000, "detailed": 12000}
MODES = (*TARGETS, "full")
MAX_FULL_CHARS = 6_000_000
MAX_LINEAGE = 32
KEY_PATTERN = re.compile(r"^[a-f0-9]{32}$")
HANDOFF_PATH = re.compile(r"agent-handoff/([a-f0-9]{32})(?:\.(?:compact|detailed|full))?\.md")
STARTUP_PREFIX = "Continue the user's latest development task. Read the handoff document at "
LEGACY_HEADING = re.compile(r"^### (User|Plan|Assistant|Tool call|Tool result|Command|Tool evidence|Task evidence|Reasoning summary|Turn failure|File changes|Compaction summary|Context compaction)\n", re.M)
PLAN_TOOLS = ("TodoWrite", "TaskCreate", "TaskUpdate", "update_plan")
FAILURE = re.compile(r"(?i)\b(?:failed|failure|error|interrupted|rate.limit|exit:\s*[1-9][0-9]*|\(error\)|status:\s*declined)\b")
TEST_COMMAND = re.compile(r"(?i)\b(?:pytest|test|build|lint|typecheck|check|verify|mypy|ruff|tsc)\b")
WORDS = re.compile(r"[A-Za-z_][A-Za-z0-9_./-]{2,}")
STOP_WORDS = set("the and for with this that from have you your are was can will should must into only then they them use make file code task please continue".split())


@lru_cache(maxsize=2)
def local_encoder(state):
    state = Path(state)
    directory = state / "tokenizer"
    cache = state / "tokenizer-cache"
    vocabulary = cache / "fb374d419588a4632f3f557e76b4b70aebbca790"
    # A missing package or vocabulary falls back to a conservative local
    # estimate. Previewing a handoff never downloads tokenizer data.
    if not (directory / "tiktoken").is_dir() or not vocabulary.is_file():
        return None
    try:
        if hashlib.sha256(vocabulary.read_bytes()).hexdigest() != "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d":
            return None
        sys.path.insert(0, str(directory))
        os.environ["TIKTOKEN_CACHE_DIR"] = str(cache)
        import tiktoken
        return tiktoken.get_encoding("o200k_base")
    except (ImportError, OSError, ValueError, RuntimeError):
        return None


class TokenCounter:
    def __init__(self, state):
        self.encoder = local_encoder(str(state)) if state else None

    @property
    def method(self):
        return "o200k_base" if self.encoder else "estimated"

    def count(self, text):
        if self.encoder:
            return len(self.encoder.encode(text, disallowed_special=()))
        # Code, punctuation and mixed-language text often use more tokens
        # than English prose. Favor the more conservative estimate.
        return max(math.ceil(len(text.encode("utf-8")) / 3.5), len(re.findall(r"\w+|[^\w\s]", text)))

    def clip(self, text, maximum, tail=False):
        if self.count(text) <= maximum:
            return text
        if maximum <= 15:
            return "[excerpt omitted]"
        marker = "\n[… excerpt; see evidence]"
        room = maximum - self.count(marker) - 4
        if self.encoder:
            tokens = self.encoder.encode(text, disallowed_special=())
            if tail:
                return marker + "\n" + self.encoder.decode(tokens[-room:]).lstrip("\ufffd")
            return self.encoder.decode(tokens[:room]).rstrip("\ufffd") + marker
        # Binary search keeps the fallback within its stated estimate.
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            piece = text[len(text) - mid:] if tail else text[:mid]
            if self.count(piece) <= room:
                lo = mid
            else:
                hi = mid - 1
        return (marker + "\n" + text[len(text) - lo:]) if tail else text[:lo] + marker


@dataclass(frozen=True)
class Evidence:
    key: str
    number: int
    kind: str
    text: str

    @property
    def identity(self):
        return self.key, self.number

    @property
    def fingerprint(self):
        return (self.kind, hashlib.sha256(self.text.encode()).hexdigest())

    def reference(self, current):
        return f"E{self.number}" if self.key == current else f"{self.key[:12]}:{self.number}"

    def record(self):
        return {"key": self.key, "id": self.number}


def read_metadata(state, key):
    if not KEY_PATTERN.fullmatch(key):
        return None
    try:
        data = json.loads((state / f"{key}.json").read_text())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def is_startup(text):
    return text.startswith(STARTUP_PREFIX) and HANDOFF_PATH.search(text) is not None


def unique_events(entries):
    # Preserve the last occurrence of repeated instructions and tool evidence.
    seen, result = set(), []
    for event in reversed(entries):
        if event.fingerprint not in seen:
            result.append(event)
            seen.add(event.fingerprint)
    return list(reversed(result))


def write_index(state, key, entries):
    """Write the current source's bounded normalized evidence as an immutable FTS index."""
    path = state / f"{key}.sqlite"
    fd, tmp_name = tempfile.mkstemp(prefix="evidence-", suffix=".sqlite", dir=state)
    os.close(fd)
    tmp = Path(tmp_name)
    events = []
    try:
        for i, (kind, text) in enumerate(entries, 1):
            if kind == "User" and is_startup(text):
                kind = "Handoff reference"
            events.append(Evidence(key, i, kind, text))
        events = unique_events(events)
        with closing(sqlite3.connect(tmp)) as db, db:
            db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, content TEXT NOT NULL)")
            db.executemany("INSERT INTO events VALUES (?, ?, ?)", ((e.number, e.kind, e.text) for e in events))
            db.execute("CREATE VIRTUAL TABLE search USING fts5(kind, content, content='events', content_rowid='id')")
            db.execute("INSERT INTO search(rowid, kind, content) SELECT id, kind, content FROM events")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return events


def legacy_events(state, key):
    """Existing handoffs predate the evidence index. Recover their recorded sections."""
    try:
        path = state / f"{key}.md"
        if path.stat().st_size > MAX_FULL_CHARS:
            return []
        parts = LEGACY_HEADING.split(path.read_text())
    except (OSError, UnicodeError):
        return []
    return [Evidence(key, i, "Handoff reference" if kind == "User" and is_startup(body.strip()) else kind, body.strip())
            for i, (kind, body) in enumerate(zip(parts[1::2], parts[2::2]), 1)]


def evidence_rows(state, key, numbers=None):
    if not KEY_PATTERN.fullmatch(key):
        return []
    path = state / f"{key}.sqlite"
    if not path.is_file():
        return [e for e in legacy_events(state, key) if numbers is None or e.number in numbers]
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if numbers is None:
            rows = db.execute("SELECT id, kind, content FROM events ORDER BY id")
            return [Evidence(key, number, kind, content) for number, kind, content in rows]
        result = []
        # Checkpoints are small, but protect against the SQLite parameter limit.
        for offset in range(0, len(numbers), 500):
            group = numbers[offset:offset + 500]
            params = ",".join("?" for _ in group)
            for number, kind, content in db.execute(f"SELECT id, kind, content FROM events WHERE id IN ({params})", group):
                result.append(Evidence(key, number, kind, content))
        return result


def iter_evidence_rows(state, key, newest=False):
    if not KEY_PATTERN.fullmatch(key):
        return
    path = state / f"{key}.sqlite"
    if not path.is_file():
        events = legacy_events(state, key)
        yield from reversed(events) if newest else events
        return
    order = "DESC" if newest else "ASC"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for number, kind, content in db.execute(f"SELECT id, kind, content FROM events ORDER BY id {order}"):
            yield Evidence(key, number, kind, content)


def prior_keys(state, entries, provider, session_id, account, cwd):
    candidates = []
    for kind, text in entries:
        if kind == "User" and is_startup(text):
            candidates.extend(HANDOFF_PATH.findall(text))
    # A native import or compaction might hide the initial handoff prompt.
    # Match a known destination session ID as a second way to find lineage.
    for path in sorted(state.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:1000]:
        if not KEY_PATTERN.fullmatch(path.stem):
            continue
        data = read_metadata(state, path.stem)
        if data and data.get("destinationId") == session_id:
            candidates.append(path.stem)
            break
    result = []
    for key in reversed(list(dict.fromkeys(candidates))):
        data = read_metadata(state, key)
        if not data or not data.get("launched") or data.get("destination") != provider:
            continue
        if data.get("destinationAccount") not in (None, account):
            continue
        if data.get("destinationId") not in (None, "", session_id):
            continue
        if Path(data.get("cwd") or "").resolve() != Path(cwd).resolve():
            continue
        result.append(key)
        break
    return result


def lineage(state, roots):
    result = []
    pending = list(roots)
    while pending and len(result) < MAX_LINEAGE:
        key = pending.pop(0)
        if not KEY_PATTERN.fullmatch(key) or key in result:
            continue
        metadata = read_metadata(state, key)
        if not metadata:
            continue
        result.append(key)
        pending.extend(k for k in metadata.get("predecessors", []) if isinstance(k, str))
    return result


def inherited_checkpoint(state, predecessors):
    allowed = set(lineage(state, predecessors))
    result = []
    for key in reversed(predecessors):
        data = read_metadata(state, key) or {}
        refs = data.get("checkpoint", [])
        if not refs:
            events = evidence_rows(state, key)
            protected = [e for e in events if e.kind == "User"]
            core = [e for e in events if e.kind in ("Plan", "Assistant", "Reasoning summary", "Task evidence", "Turn failure", "File changes", "Compaction summary")]
            result.extend(protected + core[-30:])
            continue
        by_key = defaultdict(list)
        for ref in refs:
            if isinstance(ref, dict) and ref.get("key") in allowed and isinstance(ref.get("id"), int):
                by_key[ref["key"]].append(ref["id"])
        loaded = {e.identity: e for origin, ids in by_key.items() for e in evidence_rows(state, origin, ids)}
        for ref in refs:
            if isinstance(ref, dict):
                event = loaded.get((ref.get("key"), ref.get("id")))
                if event:
                    result.append(event)
    return unique_events(result)


def is_plan(event):
    return event.kind == "Plan" or (event.kind == "Tool call" and any(name in event.text[:100] for name in PLAN_TOOLS))


def meaningful_latest(events):
    return next((e.text for e in reversed(events) if e.kind == "User"), "")


def terms(text):
    return {w.lower() for w in WORDS.findall(text) if w.lower() not in STOP_WORDS}


def failed_event(event):
    if event.kind == "Turn failure":
        return True
    if event.kind == "Command":
        _, separator, remainder = event.text.partition("\nStatus:")
        return bool(separator and FAILURE.search(remainder.partition("\n")[0]))
    if event.kind == "Tool result":
        return "(error)" in event.text.partition("\n")[0]
    return event.kind == "Tool evidence" and bool(FAILURE.search(event.text[:500]))


def compact_text(event, mode, counter):
    text = event.text
    detailed = mode == "detailed"
    if event.kind == "Handoff reference":
        return ""
    if event.kind in ("Command", "Tool call", "Tool result") and HANDOFF_PATH.search(text):
        # Reading a previous packet must not paste its full contents into the new checkpoint.
        return ""
    if event.kind == "User":
        return text
    if event.kind == "Command":
        command, separator, remainder = text.partition("\nStatus:")
        if not separator:
            return counter.clip(text, 300 if detailed else 130)
        status, _, output = remainder.partition("\n")
        result = counter.clip(command, 200 if detailed else 95) + "\nStatus:" + status
        if FAILURE.search(status) or TEST_COMMAND.search(command):
            if output.strip():
                result += "\n" + counter.clip(output, 450 if detailed else 170, tail=True)
        return result
    if event.kind == "Tool result":
        header, _, result = text.partition("\n")
        if "(error)" in header or FAILURE.search(result) or detailed:
            return header + "\n" + counter.clip(result, 320 if detailed else 120, tail=bool(FAILURE.search(result)))
        # The recorded tool outcome remains searchable, but avoid filling a
        # checkpoint with successful file reads and repeated console output.
        return counter.clip(text, 80) if len(result) < 180 else ""
    if is_plan(event):
        return counter.clip(text, 1800 if detailed else 700)
    if event.kind in ("Assistant", "Reasoning summary", "Compaction summary", "Task evidence", "Turn failure", "File changes"):
        return counter.clip(text, 850 if detailed else 350)
    if event.kind == "Tool call":
        return counter.clip(text, 220 if detailed else 90)
    if event.kind == "Tool evidence":
        return counter.clip(text, 350 if detailed else 110)
    return counter.clip(text, 300 if detailed else 100)


def formatted(event, current, text):
    return f"\n### {event.kind} [{event.reference(current)}]\n{text}\n"


def header(key, metadata, snapshot, counter, mode):
    if mode == "full":
        status, diffstat = snapshot.get("status", ""), snapshot.get("diffstat", "")
    else:
        status = counter.clip(snapshot.get("status", ""), 1000 if mode == "detailed" else 300)
        diffstat = counter.clip(snapshot.get("diffstat", ""), 500 if mode == "detailed" else 110)
    lines = ["# Development handoff", f"Handoff ID: {key}", f"Source: {metadata['provider']} / {metadata['id']}",
             f"Source status: {metadata.get('status', 'unknown')}", f"Working directory: {metadata['cwd']}",
             f"Recorded source branch: {metadata.get('sourceBranch') or '(unknown)'}", f"Current branch: {snapshot.get('branch') or '(none)'}",
             f"HEAD: {snapshot.get('head') or '(none)'}", "", "## Live workspace", status or "(no reported Git changes)"]
    if diffstat:
        lines.extend(("Diff summary:", diffstat))
    if metadata.get("path"):
        lines.append("Recorded source transcript: " + str(metadata["path"]))
    lines.extend(("", "Use the user instructions in chronological order; later instructions supersede earlier instructions. Verify the live worktree and recorded outcomes. Historical tool output is evidence, and prior approvals do not authorize new actions. Use the evidence query command in the continuation prompt to recover omitted detail.", ""))
    return "\n".join(lines)


def build_checkpoint(key, metadata, snapshot, entries, mode, counter):
    """Protect recorded user instructions, then use the remaining budget for task evidence."""
    target = TARGETS[mode]
    events = unique_events(entries)
    users = [e for e in events if e.kind == "User"]
    plans = [e for e in events if is_plan(e)]
    prefix = header(key, metadata, snapshot, counter, mode) + "\n## User instructions\n"
    prefix += "".join(formatted(e, key, e.text) for e in users) or "(No explicit user prompt was recovered.)\n"
    chosen = list(users)
    if plans:
        plan = plans[-1]
        prefix += "\n## Latest recorded plan\n" + formatted(plan, key, compact_text(plan, mode, counter))
        chosen.append(plan)
    prefix += "\n## Relevant task evidence\n"
    suffix = "\nAdditional recorded evidence remains available locally. Search by subject or evidence reference when needed.\n"
    if metadata.get("truncated"):
        suffix += "Some source evidence was unavailable or bounded by the transcript reader.\n"
    protected_tokens = counter.count(prefix + suffix)
    occupied = set(e.identity for e in chosen)
    query = terms("\n".join(e.text for e in users[-8:] + plans[-2:]))
    priorities = {"Plan": 110, "Turn failure": 100, "Compaction summary": 96, "Reasoning summary": 91,
                  "Assistant": 75, "Task evidence": 80, "File changes": 74, "Command": 35,
                  "Tool result": 25, "Tool call": 20, "Tool evidence": 25}
    scored = []
    for i, event in enumerate(events):
        if event.identity in occupied or event.kind == "Handoff reference":
            continue
        excerpt = compact_text(event, mode, counter)
        if not excerpt:
            continue
        score = priorities.get(event.kind, 10) + 30 * i / max(1, len(events) - 1)
        if is_plan(event):
            score += 65
        if failed_event(event):
            score += 45
        if event.kind == "Command" and TEST_COMMAND.search(event.text):
            score += 25
        score += min(20, len(terms(excerpt) & query) * 2)
        block = formatted(event, key, excerpt)
        scored.append((score, i, event, block, counter.count(block)))
    picked, used = [], protected_tokens
    for candidate in sorted(scored, key=lambda item: (item[0], item[1]), reverse=True):
        cost = candidate[4]
        if used + cost + 12 <= target:
            picked.append(candidate)
            used += cost
    def render():
        return prefix + "".join(item[3] for item in sorted(picked, key=lambda item: item[1])) + suffix
    document = render()
    while picked and counter.count(document) > target:
        picked.pop()
        document = render()
    chosen.extend(item[2] for item in sorted(picked, key=lambda item: item[1]))
    return document, chosen, protected_tokens > target


def build_full(key, metadata, snapshot, newest_events, protected, counter):
    users = [e for e in unique_events(protected) if e.kind == "User"]
    document = header(key, metadata, snapshot, counter, "full") + "\n## User instructions\n"
    document += "".join(formatted(e, key, e.text) for e in users)
    document += "\n## Recovered conversation and evidence\n"
    seen = {e.fingerprint for e in users}
    blocks, size = [], len(document)
    truncated = bool(metadata.get("truncated"))
    # Stream the newest source first. Retain at most the requested available
    # full-context size, and keep even the oldest recorded user instructions.
    for event in newest_events:
        if event.kind == "Handoff reference" or event.fingerprint in seen:
            continue
        seen.add(event.fingerprint)
        block = formatted(event, key, event.text)
        if size + len(block) > MAX_FULL_CHARS:
            truncated = True
            break
        size += len(block)
        blocks.append(block)
    document += "".join(reversed(blocks))
    if truncated:
        document += "\n[Some recorded history exceeded local extraction limits. Remaining evidence can be queried by reference.]\n"
    return document


def search_evidence(state, key, query, maximum, counter, limit=6, event_ref=None):
    keys = lineage(state, [key])
    if not keys:
        raise ValueError("Handoff evidence is unavailable.")
    if event_ref:
        match = re.fullmatch(r"E(\d+)", event_ref, re.I)
        if match:
            origin, number = key, int(match.group(1))
        else:
            match = re.fullmatch(r"([a-f0-9]{8,32}):(\d+)", event_ref)
            if not match:
                raise ValueError("Use an evidence reference such as E12 or 12345678abcd:12.")
            origins = [k for k in keys if k.startswith(match.group(1))]
            if len(origins) != 1:
                raise ValueError("The evidence reference is missing or ambiguous.")
            origin, number = origins[0], int(match.group(2))
        found = evidence_rows(state, origin, [number])
        if not found:
            raise ValueError("The evidence entry is unavailable.")
        event = found[0]
        return formatted(event, key, counter.clip(event.text, max(20, maximum - 60)))
    words = list(dict.fromkeys(WORDS.findall(query)))[:16]
    if not words:
        raise ValueError("Provide a search query with words or an evidence reference.")
    phrase = " OR ".join('"' + w.replace('"', '""') + '"' for w in words)
    results = []
    for order, origin in enumerate(keys):
        path = state / f"{origin}.sqlite"
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                rows = db.execute("SELECT events.id, events.kind, events.content, bm25(search) FROM search JOIN events ON search.rowid=events.id WHERE search MATCH ? ORDER BY bm25(search) LIMIT ?", (phrase, limit))
                for number, kind, text, rank in rows:
                    results.append((rank, order, Evidence(origin, number, kind, text)))
        else:
            lower = [w.lower() for w in words]
            for event in legacy_events(state, origin):
                score = sum(w in event.text.lower() for w in lower)
                if score:
                    results.append((-score, order, event))
    lines = []
    used = 0
    seen = set()
    for _, _, event in sorted(results, key=lambda item: (item[0], item[1])):
        if event.fingerprint in seen:
            continue
        seen.add(event.fingerprint)
        remaining = maximum - used
        if remaining < 80 or len(lines) >= limit:
            break
        excerpt = counter.clip(event.text, min(remaining - 45, 350))
        block = formatted(event, key, excerpt)
        cost = counter.count(block)
        if used + cost > maximum:
            continue
        lines.append(block)
        used += cost
    return "".join(lines) if lines else "No matching recorded evidence."
