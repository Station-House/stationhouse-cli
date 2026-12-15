"""Blinded incident assessments (`stationhouse assess`): three people assess each incident without
seeing each other's work, and nobody reads any of them until all three are in. A contributor's coding
agent can do the work from here; the contributor stays the author.

  GET  /api/v1/incidents                                   -> {incidents, form}
  POST /api/v1/incidents/next                              -> {incident | null, holdMinutes}
  GET  /api/v1/incidents/<task>                            -> {incident}
  POST /api/v1/incidents/<task>/assessment                 {answers, agent?, agentName?, model?}
  GET  /api/v1/incidents/trace-consent                     -> {consent | null, current, version, url}
  POST /api/v1/incidents/assessments/<id>/trace            {agent, consentVersion, redaction, gzipBase64}

The transcript of the agent that helped is sent with an assessment only with the consent its human
gave on the site, in their browser (the page `trace-consent` names). Nothing here gives or asks for
it: an API token, the CLI's or an agent's, can't set it, and the server refuses a transcript without it.
What's sent is only the assessment's stretch (from the agent's `assess next` or `assess show` of the
incident to its `assess submit`, as its tool calls show them; `select`), and of that only what the person
and the agent wrote to each other, and the model (`conversation`, an allowlist per harness): never a
tool call, its arguments or its output. Then keys, tokens and emails are scrubbed (traces.scrub).
"""
import base64
import gzip
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.parse
from pathlib import Path

from . import traces
from .client import ApiError, request

AGENTS = ("claude-code", "codex", "antigravity", "pi", "other", "none")
BLOCKED = {
    "submitted": "you've assessed it",
    "closed": "not taking assessments",
    "join": "join the project to assess",
    "github": "connect GitHub on your profile to assess",
    "github-used": "your GitHub account has assessed it",
    "sign-in": "sign in to assess",
}
# The executables of the agents we know, as a parent process's basename shows them.
AGENT_EXECUTABLES = {"claude": "claude-code", "codex": "codex", "agy": "antigravity", "pi": "pi"}
MAX_HOPS = 20
# The most session logs looked in for a transcript.
MAX_LOGS = 200
# The harnesses whose transcripts are read and sent.
TRACE_AGENTS = ("claude-code", "codex", "antigravity", "pi")
TEXT_LIMIT = traces.TEXT_LIMIT
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _q(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")


# --- the API ------------------------------------------------------------------------------------

def listing() -> dict:
    return request("GET", "/api/v1/incidents") or {}


def pick_next() -> dict:
    return request("POST", "/api/v1/incidents/next") or {}


def show(task: str) -> dict:
    return (request("GET", f"/api/v1/incidents/{_q(task)}") or {}).get("incident") or {}


def submit(task: str, answers: dict, agent: str | None, agent_name: str | None, model: str | None) -> dict:
    body = {"answers": answers}
    for key, value in (("agent", agent), ("agentName", agent_name), ("model", model)):
        if value:
            body[key] = value
    return request("POST", f"/api/v1/incidents/{_q(task)}/assessment", body) or {}


def consent_status() -> dict:
    """The human's consent as the server keeps it: {consent: {version, agreedAt} | null, current, version, url}."""
    return request("GET", "/api/v1/incidents/trace-consent") or {}


# --- the template -------------------------------------------------------------------------------

def placeholder(field: dict) -> str:
    return f"<{field['label']}: {field['hint']} At least {field['min']} characters.>"


def template(form: dict) -> dict:
    """The answers to fill in, each with its hint: what an agent writes over."""
    risks = form.get("risks") or ["low", "medium", "high"]
    skeleton = {"risk": f"<one of: {', '.join(risks)}>"}
    for field in form.get("fields") or []:
        skeleton[field["key"]] = placeholder(field)
    return skeleton


def read_answers(path: str) -> dict:
    """The answers from a JSON file (or - for stdin): the object itself, or {"answers": {...}}."""
    try:
        text = sys.stdin.read() if path == "-" else Path(path).expanduser().read_text(encoding="utf-8")
    except OSError as e:
        raise ApiError(f"Couldn't read {path}: {e.strerror or e}") from None
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ApiError(f"{'stdin' if path == '-' else path} isn't JSON: {e}") from None
    if isinstance(data, dict) and isinstance(data.get("answers"), dict):
        data = data["answers"]
    if not isinstance(data, dict):
        raise ApiError('The answers must be a JSON object: {"risk": "low", "summary": "...", ...} (see `stationhouse assess template`).')
    unfilled = [k for k, v in data.items() if isinstance(v, str) and v.startswith("<") and v.endswith(">")]
    if unfilled:
        raise ApiError(f"Still the template's text, not answers: {', '.join(unfilled)}. Nothing was sent.")
    return data


# --- which agent this runs under -----------------------------------------------------------------

def parent_process(pid: int) -> tuple[int, str] | None:
    """(parent pid, executable) of a process, from `ps` (macOS and Linux); None if there's no such one."""
    try:
        out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    ppid, _, comm = out.partition(" ")
    if not ppid.strip().isdigit():
        return None
    return int(ppid), comm.strip()


def detect_agent(env, parent_of, pid: int) -> tuple[str, str | None]:
    """(agent, session id or None): the coding agent this runs under. Its own variables first (Claude
    Code sets CLAUDECODE=1, and CLAUDE_CODE_SESSION_ID names its session; Codex's sandbox sets
    CODEX_SANDBOX), then the processes above this one, up to MAX_HOPS, by executable name (claude,
    codex, agy for Antigravity, pi); else "none". `env` is a mapping and `parent_of(pid)` gives
    (parent pid, executable) or None, so tests pass their own."""
    if env.get("CLAUDECODE") == "1":
        return "claude-code", env.get("CLAUDE_CODE_SESSION_ID") or None
    if env.get("CODEX_SANDBOX") or env.get("CODEX_SANDBOX_NETWORK_DISABLED"):
        return "codex", None
    seen = set()
    for _ in range(MAX_HOPS):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        found = parent_of(pid)
        if not found:
            break
        pid, comm = found
        # A login shell shows as "-zsh"; a path as itself.
        name = os.path.basename(comm.strip()).lstrip("-")
        if name in AGENT_EXECUTABLES:
            return AGENT_EXECUTABLES[name], None
    return "none", None


# --- which incident, and which transcript --------------------------------------------------------

class Incident:
    """The incident an assessment is of, as a transcript names it: its task's id (a UUID) and its number."""

    def __init__(self, task_id: str | None, number: int | str | None):
        self.task_id = task_id.lower() if task_id and UUID.match(task_id.lower()) else None
        self.number = str(number).lstrip("#") if number is not None and str(number).lstrip("#").isdigit() else None
        self._shown = re.compile("|".join(
            ([rf"(?<![0-9a-f-]){re.escape(self.task_id)}(?![0-9a-f-])"] if self.task_id else [])
            + ([rf"(?<![\w#])#{self.number}(?!\d)", rf'"number":\s*{self.number}(?!\d)'] if self.number else [])
        ) or r"(?!)")

    def is_this(self, task: str | None) -> bool:
        """Whether a command's task argument (`12`, `#12`, its id) names this incident, as a whole token."""
        if not task:
            return False
        task = task.strip("'\"").lstrip("#").lower()
        return (self.number is not None and task == self.number) or (self.task_id is not None and task == self.task_id)

    def shown_in(self, text: str) -> bool:
        """Whether a command's output shows this incident's card: its id, `#12`, or `"number": 12`."""
        return bool(self._shown.search(text))

    def in_line(self, line: str) -> bool:
        """A cheap first look at a raw log line: could it hold this incident's `assess submit`?"""
        return "assess" in line and ((self.task_id is not None and self.task_id in line.lower())
                                     or (self.number is not None and re.search(rf"(?<!\d){self.number}(?!\d)", line) is not None))


# A command line that runs `stationhouse assess <sub>`: up to the end of that shell command.
INVOCATION = re.compile(r"\bassess\s+(next|show|submit|list)\b([^\n;&|)`]*)")
OPTIONS_WITH_VALUE = {"--file", "--agent", "--agent-name", "--model"}


def invocations(text: str) -> list[tuple[str, str | None]]:
    """The `assess` commands a tool call ran: (subcommand, its task argument for show and submit)."""
    found = []
    for m in INVOCATION.finditer(text):
        sub, task, skip = m.group(1), None, False
        if sub in ("show", "submit"):
            for token in m.group(2).split():
                if skip:
                    skip = False
                elif token.startswith("-"):
                    skip = token in OPTIONS_WITH_VALUE
                else:
                    task = token
                    break
        found.append((sub, task))
    return found


def _strings(value) -> list[str]:
    """Every string in a JSON value (a tool's input or output), a JSON-encoded one opened up."""
    if isinstance(value, str):
        if value[:1] in "{[":
            try:
                return _strings(json.loads(value))
            except ValueError:
                pass
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _codex_item(entry: dict) -> dict:
    """A Codex rollout line's item: a response_item's payload, or (older rollouts) the line itself."""
    item = entry.get("payload") if entry.get("type") == "response_item" else entry
    return item if isinstance(item, dict) else {}


def tool_calls(entry: dict, agent: str) -> tuple[list, list]:
    """(calls, results) in one transcript entry: each (call id or None, its strings). A result with no id
    belongs to the calls of the entry before it that had calls with no id (Antigravity's steps)."""
    calls, results = [], []
    if agent == "claude-code":
        if entry.get("type") not in ("user", "assistant"):
            return calls, results
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str):
            # A `!` command typed in Claude Code, and its output.
            calls += [(None, [m]) for m in re.findall(r"<bash-input>([\s\S]*?)</bash-input>", content)]
            results += [(None, [m]) for m in re.findall(r"<bash-stdout>([\s\S]*?)</bash-stdout>", content)]
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                calls.append((block.get("id"), _strings(block.get("input"))))
            elif isinstance(block, dict) and block.get("type") == "tool_result":
                results.append((block.get("tool_use_id"), _strings(block.get("content"))))
    elif agent == "codex":
        item = _codex_item(entry)
        kind = item.get("type")
        if kind in ("function_call", "custom_tool_call", "local_shell_call"):
            calls.append((item.get("call_id") or item.get("id"), _strings(item.get("arguments", item.get("input", item.get("action"))))))
        elif kind in ("function_call_output", "custom_tool_call_output"):
            results.append((item.get("call_id"), _strings(item.get("output"))))
    elif agent == "antigravity":
        if entry.get("type") == "PLANNER_RESPONSE":
            calls += [(None, _strings(call.get("args"))) for call in entry.get("tool_calls") or [] if isinstance(call, dict)]
        elif entry.get("type") == "GENERIC":
            results.append((None, _strings(entry.get("content"))))
    elif agent == "pi":
        message = entry.get("message") if entry.get("type") == "message" else None
        message = message if isinstance(message, dict) else {}
        role = message.get("role")
        if role == "assistant":
            calls += [(b.get("id"), _strings(b.get("arguments"))) for b in message.get("content") or [] if isinstance(b, dict) and b.get("type") == "toolCall"]
        elif role == "toolResult":
            results.append((message.get("toolCallId"), _strings(message.get("content"))))
        elif role == "bashExecution":
            ident = f"bash:{entry.get('id')}"
            calls.append((ident, _strings(message.get("command"))))
            results.append((ident, _strings(message.get("output"))))
    return calls, results


class Stretch:
    """Where an assessment's work is in a transcript: lines `start` to `end` (the `assess next` or `assess
    show` that opened the incident, and its `assess submit`), or why there's none (`found` False: no
    `assess submit` of it here; `ambiguous`: one, but no clear start, or other incidents' work inside)."""

    def __init__(self, start=None, end=None, ambiguous: str | None = None, found=True):
        self.start, self.end, self.ambiguous, self.found = start, end, ambiguous, found


def select(entries: list, agent: str, incident: Incident) -> Stretch:
    """The assessment's stretch of a transcript (its entries, None for a line that isn't JSON), from the
    tool calls the agent made: it ends at the last `assess submit` of this incident and starts at the
    latest `assess show` of it, or `assess next` whose output was its card, before that. `assess list`
    (whose output names every incident) never marks anything. Any other incident's `next`, `show` or
    `submit` between the two makes it ambiguous, and nothing is sent."""
    marks, nexts, outputs, positional = [], [], {}, []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        calls, results = tool_calls(entry, agent)
        unnamed = []
        for n, (ident, texts) in enumerate(calls):
            if ident is None:
                ident = f"@{i}:{n}"
                unnamed.append(ident)
            for sub, task in (inv for text in texts for inv in invocations(text)):
                if sub == "next":
                    nexts.append((i, ident))
                elif sub in ("show", "submit"):
                    marks.append((i, ("start" if sub == "show" else "end") if incident.is_this(task) else "other"))
        if unnamed:
            positional = unnamed
        for ident, texts in results:
            for owner in [ident] if ident is not None else positional:
                outputs.setdefault(owner, []).extend(texts)
    for i, ident in nexts:
        marks.append((i, "start" if any(incident.shown_in(t) for t in outputs.get(ident, [])) else "other"))
    ends = [i for i, kind in marks if kind == "end"]
    if not ends:
        return Stretch(found=False)
    end = max(ends)
    starts = [i for i, kind in marks if kind == "start" and i <= end]
    if not starts:
        return Stretch(ambiguous="the transcript doesn't show where the work on this incident began (its `assess next` or `assess show`), so none was sent")
    start = max(starts)
    if any(kind == "other" and start <= i <= end for i, kind in marks):
        return Stretch(ambiguous="the agent worked on another incident in the middle of this one, so the transcript wasn't sent")
    return Stretch(start, end)


def _newest(paths) -> list[Path]:
    return sorted(paths, key=_mtime, reverse=True)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def claude_code_logs(home: Path, cwd, session_id: str | None) -> list[Path]:
    """Claude Code's session logs: exactly `<session id>.jsonl` (in any project) when it names its
    session, else this directory's project's, newest first."""
    projects = home / ".claude" / "projects"
    if session_id and re.fullmatch(r"[A-Za-z0-9-]+", session_id):
        return _newest(projects.glob(f"*/{session_id}.jsonl"))
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))
    return _newest((projects / slug).glob("*.jsonl"))


def codex_logs(home: Path, cwd) -> list[Path]:
    codex = home / ".codex" / "sessions"
    return _newest(codex.rglob("rollout-*.jsonl")) if codex.is_dir() else []


def _protobuf_strings(data: bytes, prefix: bytes):
    """The length-prefixed strings in a protobuf blob that start with `prefix` (one or two byte lengths)."""
    at = data.find(prefix)
    while at != -1:
        if at >= 1 and data[at - 1] < 0x80:
            yield data[at: at + data[at - 1]]
        if at >= 2 and data[at - 2] >= 0x80 and data[at - 1] < 0x80:
            yield data[at: at + ((data[at - 2] & 0x7F) | (data[at - 1] << 7))]
        at = data.find(prefix, at + 1)


def antigravity_workspaces(home: Path, conversation: str) -> set[str]:
    """The workspaces an Antigravity conversation ran in, from its record (opened read-only and
    immutable, so nothing is written beside it): the file:// URIs in its metadata. Empty when that
    can't be read."""
    db = home / ".gemini" / "antigravity-cli" / "conversations" / f"{conversation}.db"
    if not db.is_file():
        return set()
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            blobs = [row[0] for row in con.execute("SELECT data FROM trajectory_metadata_blob") if isinstance(row[0], bytes)]
        finally:
            con.close()
    except sqlite3.Error:
        return set()
    found = set()
    for blob in blobs:
        for uri in _protobuf_strings(blob, b"file://"):
            found.add(urllib.parse.unquote(uri[len(b"file://"):].decode("utf-8", errors="replace")).rstrip("/"))
    return found


def antigravity_logs(home: Path, cwd) -> list[Path]:
    """Antigravity's transcripts (brain/<conversation>/.system_generated/logs/transcript_full.jsonl),
    newest first; those whose conversation ran in this directory before the rest."""
    brain = home / ".gemini" / "antigravity-cli" / "brain"
    if not brain.is_dir():
        return []
    logs = _newest(brain.glob("*/.system_generated/logs/transcript_full.jsonl"))[:MAX_LOGS]
    here = str(Path(cwd).resolve())
    return sorted(logs, key=lambda p: here not in antigravity_workspaces(home, p.parents[2].name))


def pi_logs(home: Path, cwd) -> list[Path]:
    """pi's sessions for this directory: ~/.pi/agent/sessions/--<path, / as ->--/*.jsonl, newest first."""
    slug = "--" + re.sub(r"[/\\:]", "-", re.sub(r"^[/\\]", "", str(Path(cwd).resolve()))) + "--"
    return _newest((home / ".pi" / "agent" / "sessions" / slug).glob("*.jsonl"))


def candidates(agent: str, session_id: str | None, home: Path, cwd) -> list[tuple[Path, str]]:
    """(log, agent) to look in, newest first, at most MAX_LOGS: only the agent's own when it's one we
    read; every one we know, newest first across them all, when none was found ("none"); nothing for an
    agent whose logs we don't read ("other")."""
    finders = {
        "claude-code": lambda: claude_code_logs(home, cwd, session_id),
        "codex": lambda: codex_logs(home, cwd),
        "antigravity": lambda: antigravity_logs(home, cwd),
        "pi": lambda: pi_logs(home, cwd),
    }
    if agent in finders:
        return [(path, agent) for path in finders[agent]()][:MAX_LOGS]
    if agent != "none":
        return []
    every = [(path, name) for name, find in finders.items() for path in find()]
    return sorted(every, key=lambda found: _mtime(found[0]), reverse=True)[:MAX_LOGS]


def _entries(lines: list[str]) -> list:
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            out.append(None)
    return out


def find_log(incident: Incident, agent: str, session_id: str | None, cwd, home: Path | None = None):
    """(log, agent, its lines, Stretch) of the newest transcript with an `assess submit` of this incident
    among its tool calls (candidates); None if there's none. An ambiguous one stops the search: an older
    log isn't this assessment's."""
    for path, name in candidates(agent, session_id, home or Path.home(), cwd):
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        if not any(incident.in_line(line) for line in lines):
            continue
        found = select(_entries(lines), name, incident)
        if found.found:
            return path, name, lines, found
    return None


# Blocks a harness puts into a message that neither the person nor the model wrote: injected context,
# hook and command output, and the like. Cut out of the text, up to their end (or the text's end).
INJECTED = re.compile(
    r"<(system-reminder|task-notification|local-command-stdout|local-command-stderr|local-command-caveat|command-stdout|"
    r"bash-input|bash-stdout|bash-stderr|environment_context|user_instructions|user_shell_command|turn_aborted|"
    r"ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)\b[^>]*>[\s\S]*?(?:</\1>|$)",
    re.IGNORECASE,
)


def _text(value, counts: dict) -> str | None:
    """A message's own words: injected blocks cut out, trimmed to TEXT_LIMIT; None when nothing's left."""
    if not isinstance(value, str):
        return None
    text, n = INJECTED.subn("", value)
    if n:
        counts["injectedRemoved"] = counts.get("injectedRemoved", 0) + n
    text = text.strip()
    if len(text) > TEXT_LIMIT:
        counts["textsTrimmed"] = counts.get("textsTrimmed", 0) + 1
        text = text[:TEXT_LIMIT] + " [...]"
    return text or None


def _texts(content, kinds, counts: dict) -> list[str]:
    """The text blocks of a message's content (a string is one), in `kinds`."""
    blocks = [{"type": next(iter(kinds)), "text": content}] if isinstance(content, str) else content if isinstance(content, list) else []
    texts = [_text(b.get("text"), counts) for b in blocks if isinstance(b, dict) and b.get("type") in kinds]
    return [t for t in texts if t]


def _model(value) -> dict:
    return {"model": value} if isinstance(value, str) and value.strip() else {}


def conversation(entry, agent: str, counts: dict) -> dict | None:
    """What of one transcript entry is sent, by allowlist, per harness: only what the person and the agent
    wrote to each other (their messages' text), and the model, in the shape the server reads it from
    (src/server/incidents/trace-model.ts). Every tool call (its arguments too), tool result, thought,
    attachment, injected block and anything else is dropped (None)."""
    if not isinstance(entry, dict):
        return None
    kind = entry.get("type")
    if agent == "claude-code":
        message = entry.get("message")
        if kind not in ("user", "assistant") or not isinstance(message, dict) or message.get("role") != kind:
            return None
        # Harness-written turns (isMeta) and subagents' own conversations (isSidechain) aren't the person's.
        if entry.get("isMeta") or entry.get("isSidechain"):
            return None
        content = message.get("content")
        if kind == "user" and isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        texts = _texts(content, ("text",), counts)
        if not texts:
            return None
        return {"type": kind, "message": {"role": kind, **(_model(message.get("model")) if kind == "assistant" else {}),
                                          "content": [{"type": "text", "text": t} for t in texts]}}
    if agent == "codex":
        if kind in ("turn_context", "session_meta"):
            model = _model((entry.get("payload") or {}).get("model") if isinstance(entry.get("payload"), dict) else None)
            return {"type": kind, "payload": model} if model else None
        item = _codex_item(entry)
        role = item.get("role")
        if item.get("type") != "message" or role not in ("user", "assistant"):
            return None
        part = "input_text" if role == "user" else "output_text"
        texts = _texts(item.get("content"), (part, "text"), counts)
        if not texts:
            return None
        return {"type": "response_item", "payload": {"type": "message", "role": role, "content": [{"type": part, "text": t} for t in texts]}}
    if agent == "antigravity":
        content = entry.get("content")
        if kind == "USER_INPUT" and entry.get("source", "USER_EXPLICIT") == "USER_EXPLICIT":
            # The person's words are its <USER_REQUEST>; the rest is what the harness added.
            if isinstance(content, str) and re.search(r"<USER_REQUEST>", content, re.IGNORECASE):
                content = "\n".join(re.findall(r"<USER_REQUEST>([\s\S]*?)(?:</USER_REQUEST>|$)", content, re.IGNORECASE))
            text = _text(content, counts)
            return {"type": kind, "content": text} if text else None
        if kind == "PLANNER_RESPONSE":
            text = _text(content, counts)
            return {"type": kind, **_model(entry.get("model")), "content": text} if text else None
        return None
    if agent == "pi":
        message = entry.get("message")
        role = message.get("role") if isinstance(message, dict) else None
        if kind != "message" or role not in ("user", "assistant"):
            return None
        texts = _texts(message.get("content"), ("text",), counts)
        if not texts:
            return None
        return {"type": kind, "message": {"role": role, **(_model(message.get("model")) if role == "assistant" else {}),
                                          "content": [{"type": "text", "text": t} for t in texts]}}
    return None


def redact(lines: list[str], agent: str, stretch: Stretch) -> tuple[str, dict]:
    """The assessment's stretch of the transcript, cut down to the conversation (`conversation`) and
    scrubbed of keys, tokens and emails, as JSONL, with counts of what was taken out."""
    counts: dict = {}
    kept = lines[stretch.start: stretch.end + 1]
    counts["linesOutside"] = len(lines) - len(kept)
    out = []
    if agent == "codex":
        # Codex records its model once a turn (turn_context), often before the stretch: the latest one
        # before it, as only its model, so the server can read it.
        for entry in reversed(_entries(lines[: stretch.start])):
            if isinstance(entry, dict) and entry.get("type") in ("turn_context", "session_meta"):
                said = conversation(entry, agent, counts)
                if said is not None:
                    out.append(json.dumps(said, ensure_ascii=False))
                    break
    for entry in _entries(kept):
        if entry is None:
            counts["unreadableLines"] = counts.get("unreadableLines", 0) + 1
            continue
        said = conversation(entry, agent, counts)
        if said is None:
            counts["entriesDropped"] = counts.get("entriesDropped", 0) + 1
            continue
        out.append(json.dumps(said, ensure_ascii=False))
    text, secrets = traces.scrub("\n".join(out) + "\n")
    counts["secrets"] = secrets
    counts["lines"] = len(out)
    return text, counts


def send_trace(assessment_id: str, incident: Incident, agent: str, session_id: str | None, cwd, consent_version: str) -> dict:
    """Finds, cuts down and sends the transcript. {"sent": True, ...} or {"sent": False, "reason": ...}."""
    if not assessment_id:
        return {"sent": False, "reason": "the platform's answer had no assessment id"}
    if agent not in TRACE_AGENTS and agent != "none":
        return {"sent": False, "reason": f"transcripts are read only from {', '.join(TRACE_AGENTS)}"}
    found = find_log(incident, agent, session_id, cwd)
    if not found:
        return {"sent": False, "reason": "no coding agent's session log here has this incident's `assess submit` among its commands"}
    log, log_agent, lines, stretch = found
    if stretch.ambiguous:
        return {"sent": False, "reason": stretch.ambiguous}
    text, counts = redact(lines, log_agent, stretch)
    if counts["lines"] == 0:
        return {"sent": False, "reason": "the session log had nothing of this assessment's conversation to send"}
    data = gzip.compress(text.encode("utf-8"))
    try:
        res = request("POST", f"/api/v1/incidents/assessments/{_q(assessment_id)}/trace", {
            "agent": log_agent,
            "consentVersion": consent_version,
            "redaction": counts,
            "gzipBase64": base64.b64encode(data).decode(),
        }) or {}
    except ApiError as e:
        body = e.body or {}
        return {"sent": False, "reason": str(e), "code": body.get("code"), "consentUrl": body.get("consentUrl")}
    return {"sent": True, "traceId": res.get("traceId"), "bytes": len(data), "path": str(log), "agent": log_agent,
            "model": res.get("model"), "redaction": counts}


# --- printing -----------------------------------------------------------------------------------

def row_line(row: dict) -> str:
    progress = f"{row.get('submitted', 0)}/{row.get('needed', 3)}"
    state = "revealed" if row.get("revealed") else progress
    note = BLOCKED.get(row.get("blocked") or "", "")
    return f"  #{row.get('number')}  {row.get('title', '')}  ({state}{', ' + note if note else ''})"


def render_list(data: dict) -> None:
    rows = data.get("incidents") or []
    if not rows:
        print("No incidents to assess yet.")
        return
    open_ = [r for r in rows if r.get("blocked") is None]
    print(f"{len(rows)} incident{'s' if len(rows) != 1 else ''}, {len(open_)} you can assess:")
    for row in rows:
        print(row_line(row))
    print("\nstationhouse assess next picks one for you; assess show <n> opens one.")


def render_view(view: dict, commitment: bool = True) -> None:
    if view.get("revealed"):
        print(f"All {view.get('needed', 3)} assessments are in; the discussion is open on the site.")
    else:
        print(f"{view.get('submitted', 0)} of {view.get('needed', 3)} assessments in. Nobody reads any until all are.")
    mine = view.get("mine")
    if mine:
        p = mine.get("provenance") or {}
        print(f"Yours is in ({(mine.get('answers') or {}).get('risk', '?')} risk).")
        if commitment and p.get("commitment"):
            print(f"Its commitment: {p['commitment']}")
    elif view.get("blocked"):
        print(f"You can't assess it: {BLOCKED.get(view['blocked'], view['blocked'])}.")


def render_card(card: dict) -> None:
    print(f"#{card.get('number')}  {card.get('title', '')}")
    if card.get("url"):
        print(card["url"])
    print()
    print((card.get("body") or "").strip())
    print()
    render_view(card.get("assessment") or {})
    view = card.get("assessment") or {}
    if view.get("blocked") is None and not view.get("mine"):
        print(f"\nWrite the answers (stationhouse assess template > answers.json), then: stationhouse assess submit {card.get('number')} --file answers.json")


def render_consent(status: dict) -> None:
    consent = status.get("consent")
    if consent and status.get("current"):
        print(f"Your agent's transcripts go with your assessments: you agreed ({consent.get('version')}, {consent.get('agreedAt')}).")
    elif consent:
        print(f"You agreed to an earlier wording ({consent.get('version')}); none are sent until you agree to {status.get('version')}.")
    else:
        print("Your agent's transcripts don't go with your assessments: you haven't agreed to share them.")
    print(f"Only you can change this, in your browser: {status.get('url')}")
