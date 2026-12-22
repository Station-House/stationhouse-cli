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
gave on the site, in their browser. The page `trace-consent` names had the switch for it; the site
shows none now, so nobody new can agree, and the CLI no longer sends anyone to that page. Nothing here
gives or asks for it: an API token, the CLI's or an agent's, can't set it, and the server refuses a
transcript without it.
Which log: the one `--transcript` names, or, under Claude Code, exactly the session it names itself;
nothing is ever searched for (`claude_code_log`). What's sent is only the assessment's stretch, as the
agent's own shell commands mark it (`select`): from its `assess next` (whose own output was the card)
or `assess show` of the incident to its `assess submit`; any doubt about it and nothing is sent. Of
that, only what the person and the agent wrote to each other, and the model (`conversation`, an
allowlist per harness; turns the harness wrote go whole): never a tool call, its arguments or its
output. Each string kept is scrubbed of keys, tokens and emails (traces.scrub) before it's serialised.
"""
import base64
import gzip
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

from . import traces
from .client import ApiError, request
from .config import config_dir

AGENTS = ("claude-code", "codex", "antigravity", "pi", "other", "none")
BLOCKED = {
    "submitted": "you've assessed it",
    "closed": "not taking assessments",
    "join": "join the project to assess",
    "github": "connect GitHub on your profile to assess",
    "github-used": "your GitHub account has assessed it",
    "sign-in": "sign in to assess",
    "reveal-pending": "all are in; send yours once it's revealed, and it's posted as your comment",
}
# What the platform's 409 for an assessment sent while the incident is held for the public log carries.
REVEAL_PENDING = "revealPending"
# The executables of the agents we know, as a parent process's basename shows them.
AGENT_EXECUTABLES = {"claude": "claude-code", "codex": "codex", "agy": "antigravity", "pi": "pi"}
MAX_HOPS = 20
# The harnesses whose transcripts are read and sent.
TRACE_AGENTS = ("claude-code", "codex", "antigravity", "pi")
TEXT_LIMIT = traces.TEXT_LIMIT
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# Where we'd most like an assessment written: in the site's form, on the incident's own page, by the
# person. `next` and `show` offer it before the card (and as `invitation` with --json, which the skill
# tells agents to pass on in these words, first).
WEB_INVITATION = ("We'd like you to assess this one on the site: the incident's page has its videos, diagrams and pictures, "
                  "and a form to write your assessment in your own words:")
OR_HERE = "Or write it here with your agent: it asks you each question and takes down your answers as you give them."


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
    """The incident an assessment is of: its task's id (a UUID) and its number, either possibly unknown."""

    def __init__(self, task_id: str | None, number: int | str | None):
        self.task_id = task_id.lower() if task_id and UUID.match(task_id.lower()) else None
        self.number = str(number).lstrip("#") if number is not None and str(number).lstrip("#").isdigit() else None

    def is_this(self, task: str | None) -> bool:
        """Whether a command's task argument (`12`, `#12`, its id) names this incident, as a whole."""
        if not task:
            return False
        task = task.lstrip("#").lower()
        return (self.number is not None and task == self.number) or (self.task_id is not None and task == self.task_id)

    def is_card(self, task_id, number) -> bool:
        """Whether a card's own id or number (as `card_of` reads them) is this incident's."""
        return ((self.task_id is not None and isinstance(task_id, str) and task_id.lower() == self.task_id)
                or (self.number is not None and number is not None and str(number) == self.number))


# A card as `assess next` prints it in text (render_card): its header line, `#12  <title>`, first, then
# its URL, `…/tasks/<number or id>`, on the next line.
CARD_HEADER = re.compile(r"^#(\d+)  [^\n]*\n(?:\S*/tasks/([0-9A-Za-z-]+)\s*$)?", re.MULTILINE)


def _json_document(text: str):
    """The one JSON document a command printed (a harness may put its own lines before it), or None."""
    text = text.replace("\r\n", "\n")
    try:
        return json.loads(text)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for m in re.finditer(r"^[{\[]", text, re.MULTILINE):
        try:
            value, end = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if not text[end:].strip():
            return value
    return None


def card_of(output: str, as_json: bool) -> tuple[str | None, str | None] | None:
    """(task id, number) of the card an `assess next` printed, from its own output only: with --json the
    answer's top-level `incident`; in text the card's header line (the first line `#<n>  …`, never a `#n`
    in its body) and the URL under it. None when the output shows no card."""
    if as_json:
        doc = _json_document(output)
        card = doc.get("incident") if isinstance(doc, dict) else None
        if not isinstance(card, dict):
            return None
        number = card.get("number")
        return (card.get("taskId") if isinstance(card.get("taskId"), str) else None,
                str(number) if isinstance(number, int) and not isinstance(number, bool) else None)
    m = CARD_HEADER.search(output.replace("\r\n", "\n"))
    return (m.group(2), m.group(1)) if m else None


# --- the assess commands a transcript's shell commands ran ----------------------------------------

PROGRAMS = {"stationhouse", "sth"}
# Of each `assess` subcommand that marks a stretch: its flags, and its options that take a value.
MARKERS = {
    "next": ({"--json"}, set()),
    "show": ({"--json"}, set()),
    # Keep in step with `assess submit`'s options in cli.py (test_markers_know_every_option_the_cli_takes).
    "submit": ({"--json", "--no-trace", "--print-answers-on-failure"}, {"--file", "--agent", "--agent-name", "--model", "--transcript"}),
}
# Mentions the CLI's `assess` at all: a command that does and isn't one clean marker is ambiguous.
MENTIONS_ASSESS = re.compile(r"\b(?:stationhouse|sth)\b[\s\S]*\bassess\b")
OPERATOR_CHARS = set("();<>|&")


class Marker:
    """One `stationhouse assess next|show|submit` a shell command ran: its subcommand, its task argument
    (show and submit) and whether it printed JSON."""

    def __init__(self, sub: str, task: str | None, as_json: bool):
        self.sub, self.task, self.as_json = sub, task, as_json

    def __repr__(self):
        return f"Marker({self.sub!r}, {self.task!r}, {self.as_json!r})"


# What a command that mentions `assess` but isn't one clean marker is: nothing can be read from it.
UNCLEAR = "unclear"
# A command that runs the CLI's `assess` and marks nothing (`assess list|template|consent` on its own):
# harmless inside a stretch, but it's an `assess` command, so after the submit it means the submit isn't
# the last one.
QUIET = "quiet"


def _comment(command: str) -> bool:
    """Whether a shell could read a `#` in the command as a comment's start: one that isn't quoted or
    escaped and begins a word (at the start, after a space or an operator). One inside a word
    (`incident#1.json`) is the word's."""
    quote, escaped, prev = None, False, " "
    for ch in command:
        if escaped:
            escaped, prev = False, "x"
        elif quote:
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"':
                escaped = True
            prev = "x"
        elif ch == "\\":
            escaped, prev = True, "x"
        elif ch in "'\"":
            quote, prev = ch, "x"
        else:
            if ch == "#" and (prev.isspace() or prev in OPERATOR_CHARS):
                return True
            prev = ch
    return False


def _tokens(command: str) -> list[str] | None:
    """The words of a shell command, operators and redirections as words of their own; None when the
    command has a newline, `$(`, a backtick or a comment (_comment), or doesn't parse. A `#` is the word's
    it's in: shlex reads no comments, which would hide the rest of the command."""
    if "\n" in command.strip() or "`" in command or "$(" in command or _comment(command):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def marker_of(argv: list[str]):
    """A Marker for words that are exactly one `stationhouse` (or `sth`, a path before it allowed)
    `assess next|show|submit` with its own flags and arguments; None for one that marks nothing (`assess
    list`, `template`, `consent`); UNCLEAR for anything else."""
    if not argv or os.path.basename(argv[0]) not in PROGRAMS:
        return UNCLEAR
    at, as_json = 1, False
    while at < len(argv) and argv[at] == "--json":
        at, as_json = at + 1, True
    if at + 1 >= len(argv) or argv[at] != "assess":
        return UNCLEAR
    sub, rest = argv[at + 1], argv[at + 2:]
    if sub in ("list", "template", "consent"):
        return None
    if sub not in MARKERS:
        return UNCLEAR
    flags, valued = MARKERS[sub]
    positional, at = [], 0
    while at < len(rest):
        word = rest[at]
        name = word.split("=", 1)[0]
        if word in flags:
            as_json = as_json or word == "--json"
        elif name in valued:
            if "=" not in word:
                at += 1
                if at >= len(rest):
                    return UNCLEAR
        elif word.startswith("-") and not re.fullmatch(r"#?\d+", word):
            return UNCLEAR
        else:
            positional.append(word)
        at += 1
    if len(positional) != (0 if sub == "next" else 1):
        return UNCLEAR
    return Marker(sub, positional[0] if positional else None, as_json)


def command_marker(command):
    """What one shell command (a string, or an argv list run with no shell) means for the stretch: a
    Marker, None (nothing to do with `assess`, or `assess list|template|consent` run on its own), or
    UNCLEAR: it mentions `stationhouse|sth … assess` but isn't exactly one invocation of it (shell
    operators, `$(…)`, backticks, newlines, another program running it, flags it doesn't take)."""
    if isinstance(command, list):
        if not all(isinstance(w, str) for w in command):
            return None
        # `bash -lc '<script>'` and the like run a script: read the script.
        if len(command) == 3 and os.path.basename(command[0]) in ("bash", "sh", "zsh") and re.fullmatch(r"-[a-z]*c[a-z]*", command[1]):
            return command_marker(command[2])
        return marker_of(command) if MENTIONS_ASSESS.search(" ".join(command)) else None
    if not isinstance(command, str) or not MENTIONS_ASSESS.search(command):
        return None
    words = _tokens(command)
    if words is None or any(w and set(w) <= OPERATOR_CHARS - set("<>") for w in words):
        return UNCLEAR
    words = _without_redirections(words)
    return UNCLEAR if words is None else marker_of(words)


def _without_redirections(words: list[str]) -> list[str] | None:
    """The words without their redirections (`> answers.json`, `2>&1`, `2> err`): each operator, its
    target and the file descriptor before it. None for one with no target."""
    out: list[str] = []
    skip = False
    for n, word in enumerate(words):
        if skip:
            skip = False
            continue
        if word and set(word) <= OPERATOR_CHARS and set(word) & set("<>"):
            if n + 1 >= len(words) or (words[n + 1] and set(words[n + 1]) <= OPERATOR_CHARS):
                return None
            if out and out[-1].isdigit() and word[0] in "<>":
                out.pop()
            skip = True
            continue
        out.append(word)
    return out


def _text_of(value) -> str:
    """A tool result's text: a string, or the text blocks of a list."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(b.get("text", "") for b in value if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _mentions(value) -> bool:
    """Whether a tool call's input (any JSON value) mentions the CLI's `assess` anywhere."""
    return bool(MENTIONS_ASSESS.search(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)))


def _arguments(value) -> dict:
    """A tool call's arguments: an object, or a JSON-encoded one."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _codex_item(entry: dict) -> dict:
    """A Codex rollout line's item: a response_item's payload, or (older rollouts) the line itself."""
    item = entry.get("payload") if entry.get("type") == "response_item" else entry
    return item if isinstance(item, dict) else {}


# Codex's shell tools (function calls), and the tools that run commands without being one we can read
# (code mode's `exec`, input to a running shell): an `assess` in those is never a marker, only unclear.
CODEX_SHELLS = {"shell", "shell_command", "exec_command", "container.exec", "local_shell"}
CODEX_RUNNERS = {"exec", "js_repl", "write_stdin", "unified_exec"}
ANTIGRAVITY_RUNNERS = {"send_command_input"}
# Blocks a harness writes into a person's turn when the person runs a shell command themselves.
TYPED_COMMANDS = re.compile(r"^\s*<bash-input>")


class Event:
    """Something in a transcript the stretch is read from: at entry `line`, a Marker (or UNCLEAR) and,
    for a `next`, the output that came back to it."""

    def __init__(self, line: int, marker, ident=None):
        self.line, self.marker, self.ident, self.output = line, marker, ident, None


def shell_events(entries: list, agent: str) -> list[Event]:
    """The `assess` commands the agent's shell tool calls ran, in order, each with its own output: Claude
    Code's `Bash` tool, Codex's shell function calls and `local_shell_call`, Antigravity's `run_command`,
    pi's `bash` tool. Never a file write, an edit or a patch, nor anyone's prose. Outputs are paired to
    their call by its id; Antigravity's results have none, and are paired to its calls in order, one each.
    A command the person ran themselves in the harness, or another tool that runs commands, that mentions
    `assess` is UNCLEAR."""
    events: list[Event] = []
    by_id: dict = {}
    waiting: list = []      # Antigravity: its calls, in order, each waiting for its result

    def call(line, ident, marker, command=None):
        if marker is None:
            if command is None or not _mentions(command):
                return
            marker = QUIET
        event = Event(line, marker, ident)
        events.append(event)
        if ident is not None:
            by_id[ident] = event

    def result(ident, text):
        event = by_id.get(ident) if ident is not None else None
        if event is not None and event.output is None:
            event.output = text

    for line, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        if agent == "claude-code":
            if entry.get("type") not in ("user", "assistant"):
                continue
            content = (entry.get("message") or {}).get("content") if isinstance(entry.get("message"), dict) else None
            if isinstance(content, str) and TYPED_COMMANDS.match(content) and MENTIONS_ASSESS.search(content):
                call(line, None, UNCLEAR)
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name") == "Bash":
                    command = (block.get("input") or {}).get("command") if isinstance(block.get("input"), dict) else None
                    marker = command_marker(command)
                    # A subagent's commands are never this conversation's markers.
                    call(line, block.get("id"), UNCLEAR if entry.get("isSidechain") and marker is not None else marker, command)
                elif block.get("type") == "tool_result":
                    result(block.get("tool_use_id"), _text_of(block.get("content")))
        elif agent == "codex":
            item = _codex_item(entry)
            kind, ident = item.get("type"), item.get("call_id") or item.get("id")
            if kind == "local_shell_call":
                action = item.get("action") if isinstance(item.get("action"), dict) else {}
                call(line, ident, command_marker(action.get("command")), action.get("command"))
            elif kind in ("function_call", "custom_tool_call"):
                raw = next((item.get(k) for k in ("arguments", "input") if item.get(k) is not None), None)
                if item.get("name") in CODEX_SHELLS:
                    args = _arguments(raw)
                    command = args.get("command") if args.get("command") is not None else args.get("cmd")
                    call(line, ident, command_marker(command), command)
                elif item.get("name") in CODEX_RUNNERS and raw is not None and _mentions(raw):
                    call(line, ident, UNCLEAR)
            elif kind in ("function_call_output", "local_shell_call_output", "custom_tool_call_output"):
                output = item.get("output")
                if isinstance(output, str):
                    wrapped = _arguments(output) if output[:1] == "{" else {}
                    output = wrapped["output"] if isinstance(wrapped.get("output"), str) else output
                result(item.get("call_id"), _text_of(output))
            elif kind == "message" and item.get("role") == "user":
                # A command the person ran themselves (`!` in Codex), as Codex records it.
                text = _text_of(item.get("content"))
                if "<user_shell_command>" in text and MENTIONS_ASSESS.search(text):
                    call(line, None, UNCLEAR)
        elif agent == "antigravity":
            if entry.get("type") == "PLANNER_RESPONSE":
                for n, tool in enumerate(entry.get("tool_calls") or []):
                    if not isinstance(tool, dict):
                        continue
                    ident = f"@{line}:{n}"
                    waiting.append((ident, tool.get("name")))
                    args = tool.get("args") if isinstance(tool.get("args"), dict) else {}
                    if tool.get("name") == "run_command":
                        call(line, ident, command_marker(args.get("CommandLine")), args.get("CommandLine"))
                    elif tool.get("name") in ANTIGRAVITY_RUNNERS and _mentions(args):
                        call(line, ident, UNCLEAR)
            elif entry.get("type") == "GENERIC" and waiting:
                ident, name = waiting.pop(0)
                # A command's result has its exit code; anything else isn't this call's.
                if name != "run_command" or "exit_code" in entry:
                    result(ident, _text_of(entry.get("content")))
        elif agent == "pi":
            message = entry.get("message") if entry.get("type") == "message" and isinstance(entry.get("message"), dict) else {}
            role = message.get("role")
            if role == "assistant":
                for block in message.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "toolCall" and block.get("name") == "bash":
                        args = block.get("arguments") if isinstance(block.get("arguments"), dict) else {}
                        call(line, block.get("id"), command_marker(args.get("command")), args.get("command"))
            elif role == "toolResult":
                result(message.get("toolCallId"), _text_of(message.get("content")))
            elif role == "bashExecution" and isinstance(message.get("command"), str) and MENTIONS_ASSESS.search(message["command"]):
                call(line, None, UNCLEAR)
    return events


class Stretch:
    """Where an assessment's work is in a transcript: entries `start` to `end` (the `assess next` or
    `assess show` that opened the incident, and its `assess submit`), or why there's none (`found` False:
    no `assess submit` of it here; `ambiguous`: one, but nothing can be sent, and why)."""

    def __init__(self, start=None, end=None, ambiguous: str | None = None, found=True):
        self.start, self.end, self.ambiguous, self.found = start, end, ambiguous, found


def select(entries: list, agent: str, incident: Incident) -> Stretch:
    """The assessment's stretch of a transcript (its entries, None for a line that isn't JSON), from the
    agent's shell commands only (shell_events). It ends at this `assess submit`: the last command in the
    log that runs the CLI's `assess` at all, which must be one clean `assess submit` of this incident
    whose output isn't in the log yet (it's still running: this invocation). Anything else last (a
    command that isn't one clean marker, another incident's, an `assess list`, a submit that already
    finished) sends nothing: this invocation can't be told from an earlier one. It starts at the latest
    opening of it before that: an `assess show` of it, or an `assess next` whose own output was its card
    (card_of). Nothing is sent (`ambiguous`) when there's no opening, or when the entries from the
    opening to the submit hold anything else of the CLI's `assess` but a QUIET command: a submit of any
    incident (this one's too: a failed submit and its retry need a fresh opening between them), an
    opening of another (a `next` whose card isn't this one's counts), or a command that mentions `assess`
    and isn't one clean `next`, `show` or `submit` (UNCLEAR)."""
    events = shell_events(entries, agent)

    def submits_this(e: Event) -> bool:
        return isinstance(e.marker, Marker) and e.marker.sub == "submit" and incident.is_this(e.marker.task)

    if not any(submits_this(e) for e in events):
        return Stretch(found=False)
    end = len(events) - 1
    last = events[end]
    if last.marker is UNCLEAR:
        return Stretch(ambiguous="the last `assess` command in the session's log isn't one clean `assess submit` of this incident (it's combined with other commands, or run another way), so this submit can't be told from an earlier one and its transcript wasn't sent")
    if not submits_this(last):
        return Stretch(ambiguous="the last `assess` command in the session's log isn't this incident's `assess submit`, so this submit can't be told from an earlier one and its transcript wasn't sent")
    if last.output is not None:
        return Stretch(ambiguous="the last `assess submit` of this incident in the session's log had already finished, so it isn't this one, and its transcript wasn't sent")

    def opens(e: Event) -> bool:
        m = e.marker
        if not isinstance(m, Marker):
            return False
        if m.sub == "show":
            return incident.is_this(m.task)
        if m.sub == "next":
            card = card_of(e.output, m.as_json) if isinstance(e.output, str) else None
            return card is not None and incident.is_card(*card)
        return False

    starts = [n for n in range(end) if opens(events[n])]
    if not starts:
        return Stretch(ambiguous="the session's log doesn't show where the work on this incident began (an `assess next` that printed its card, or an `assess show` of it)")
    start = starts[-1]
    first, last_line = events[start].line, last.line
    for n, e in enumerate(events):
        if n in (start, end) or not first <= e.line <= last_line or e.marker is QUIET:
            continue
        if e.marker is UNCLEAR:
            return Stretch(ambiguous="a command in the middle of this assessment ran `assess` in a way the CLI can't read (with other commands, or another program), so its transcript wasn't sent")
        if e.marker.sub == "submit":
            return Stretch(ambiguous="an `assess submit` came between this incident's opening and this submit (a failed one needs a fresh `assess show` before its retry), so its transcript wasn't sent")
        if not opens(e):
            return Stretch(ambiguous="the agent opened another incident in the middle of this one, so its transcript wasn't sent")
    return Stretch(first, last_line)


def claude_code_log(home: Path, session_id: str | None) -> Path | None:
    """Claude Code's log of the session it names (CLAUDE_CODE_SESSION_ID): exactly `<id>.jsonl`, in
    whichever of ~/.claude/projects/*/ holds it; None if none or more than one does."""
    if not session_id or not re.fullmatch(r"[A-Za-z0-9-]+", session_id):
        return None
    found = list((home / ".claude" / "projects").glob(f"*/{session_id}.jsonl"))
    return found[0] if len(found) == 1 else None


def _entries(lines: list[str]) -> list:
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            out.append(None)
    return out


# --- what of the stretch is sent ------------------------------------------------------------------

# The wrappers a harness writes into a turn of the person's that the person didn't write: command and
# hook output, injected context, the editor's selection. A turn with one anywhere in it (opening or
# closing, at its start or after the person's own words) is dropped whole, as is one that opens with
# Codex's AGENTS.md instructions.
INJECTED_TAGS = (
    "system-reminder", "task-notification", "local-command-stdout", "local-command-stderr", "local-command-caveat",
    "command-name", "command-message", "command-args", "command-stdout", "command-stderr", "bash-input", "bash-stdout",
    "bash-stderr", "ide_selection", "ide_opened_file", "ide_diagnostics", "user-prompt-submit-hook", "post-tool-use-hook",
    "environment_context", "user_instructions", "user_shell_command", "turn_aborted", "permissions", "skill",
)
INJECTED_TURN = re.compile(r"</?(?:" + "|".join(re.escape(t) for t in INJECTED_TAGS) + r")\b|^\s*# AGENTS\.md instructions", re.IGNORECASE)
# What a harness opens a turn of its own with, where it has no flag or known wrapper: any other tag, another
# agent's message, an image's path, an interruption, a caveat. A turn of the person's that happens to open
# with a tag goes too: better that than sending what they didn't write.
HARNESS_OPENING = re.compile(r"\s*(?:</?[a-z][\w-]*[\s>/]|Another Claude session sent |\[Image\b|\[Request interrupted|Caveat: The messages below)", re.IGNORECASE)
# Claude Code's flags on entries that aren't the person's or the agent's own words in this conversation.
CLAUDE_NOT_SAID = ("isMeta", "isSidechain", "isCompactSummary", "isVisibleInTranscriptOnly")


def _trim(text, counts: dict) -> str | None:
    """A message's text trimmed to TEXT_LIMIT; None when there's none."""
    if not isinstance(text, str) or not text.strip():
        return None
    text = text.strip()
    if len(text) > TEXT_LIMIT:
        counts["textsTrimmed"] = counts.get("textsTrimmed", 0) + 1
        text = text[:TEXT_LIMIT] + " [...]"
    return text


def _blocks(content, kinds) -> list:
    """The text of a message's content blocks in `kinds` (a string is one block)."""
    if isinstance(content, str):
        return [content]
    return [b.get("text") for b in content if isinstance(b, dict) and b.get("type") in kinds] if isinstance(content, list) else []


def _said(texts: list, counts: dict, person: bool) -> list[str] | None:
    """A turn's texts, or None for the whole turn when it's the person's and the harness wrote it."""
    if person and any(isinstance(t, str) and (INJECTED_TURN.search(t) or HARNESS_OPENING.match(t)) for t in texts):
        counts["injectedTurns"] = counts.get("injectedTurns", 0) + 1
        return None
    kept = [t for t in (_trim(t, counts) for t in texts) if t]
    return kept or None


def _model(value) -> dict:
    return {"model": value} if isinstance(value, str) and value.strip() else {}


def conversation(entry, agent: str, counts: dict) -> dict | None:
    """What of one transcript entry is sent, by allowlist, per harness: only what the person and the agent
    wrote to each other (their messages' text), and the model, in the shape the server reads it from
    (src/server/incidents/trace-model.ts). A turn of the person's that the harness wrote, or wrote into
    (command output, injected context, an editor selection: a wrapper of INJECTED_TURN anywhere in it, and
    Claude Code's CLAUDE_NOT_SAID entries) is dropped whole; nothing is cut out of a turn. Every tool call (its arguments too), tool result,
    thought, attachment and anything else is dropped (None)."""
    if not isinstance(entry, dict):
        return None
    kind = entry.get("type")
    if agent == "claude-code":
        message = entry.get("message")
        if kind not in ("user", "assistant") or not isinstance(message, dict) or message.get("role") != kind:
            return None
        if any(entry.get(flag) for flag in CLAUDE_NOT_SAID):
            return None
        content = message.get("content")
        if kind == "user" and isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        texts = _said(_blocks(content, ("text",)), counts, kind == "user")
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
        texts = _said(_blocks(item.get("content"), (part, "text")), counts, role == "user")
        if not texts:
            return None
        return {"type": "response_item", "payload": {"type": "message", "role": role, "content": [{"type": part, "text": t} for t in texts]}}
    if agent == "antigravity":
        content = entry.get("content")
        if kind == "USER_INPUT" and entry.get("source") == "USER_EXPLICIT":
            # The person's words are the <USER_REQUEST> it opens with, up to its first close; what the
            # harness adds after it is never read. A turn of any other shape goes whole.
            # A request with a harness's wrapper in it goes whole too.
            m = re.match(r"\s*<USER_REQUEST>([\s\S]*?)</USER_REQUEST>", content) if isinstance(content, str) else None
            if m is not None and INJECTED_TURN.search(m.group(1)):
                m = None
            text = _trim(m.group(1), counts) if m else None
            if m is None:
                counts["injectedTurns"] = counts.get("injectedTurns", 0) + 1
            return {"type": kind, "content": text} if text else None
        if kind == "PLANNER_RESPONSE":
            text = _trim(content, counts)
            return {"type": kind, **_model(entry.get("model")), "content": text} if text else None
        return None
    if agent == "pi":
        message = entry.get("message")
        role = message.get("role") if isinstance(message, dict) else None
        if kind != "message" or role not in ("user", "assistant"):
            return None
        texts = _said(_blocks(message.get("content"), ("text",)), counts, role == "user")
        if not texts:
            return None
        return {"type": kind, "message": {"role": role, **(_model(message.get("model")) if role == "assistant" else {}),
                                          "content": [{"type": "text", "text": t} for t in texts]}}
    return None


def _scrubbed(value, counts: dict):
    """Every string in what's kept, scrubbed of keys, tokens and emails as decoded text (traces.scrub),
    before it's serialised: so JSON escaping can't hide a secret from the patterns."""
    if isinstance(value, str):
        text, n = traces.scrub(value)
        counts["secrets"] = counts.get("secrets", 0) + n
        return text
    if isinstance(value, dict):
        return {k: _scrubbed(v, counts) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrubbed(v, counts) for v in value]
    return value


def redact(lines: list[str], agent: str, stretch: Stretch) -> tuple[str, dict]:
    """The assessment's stretch of the transcript, cut down to the conversation (`conversation`), each
    string scrubbed of keys, tokens and emails (`_scrubbed`), as JSONL, with counts of what was taken out."""
    counts: dict = {"secrets": 0}
    kept = lines[stretch.start: stretch.end + 1]
    counts["linesOutside"] = len(lines) - len(kept)
    said = []
    if agent == "codex":
        # Codex records its model once a turn (turn_context), often before the stretch: the latest one
        # before it, as only its model, so the server can read it.
        for entry in reversed(_entries(lines[: stretch.start])):
            if isinstance(entry, dict) and entry.get("type") in ("turn_context", "session_meta"):
                model = conversation(entry, agent, counts)
                if model is not None:
                    said.append(model)
                    break
    for entry in _entries(kept):
        if entry is None:
            counts["unreadableLines"] = counts.get("unreadableLines", 0) + 1
            continue
        out = conversation(entry, agent, counts)
        if out is None:
            counts["entriesDropped"] = counts.get("entriesDropped", 0) + 1
            continue
        said.append(out)
    out = [json.dumps(_scrubbed(s, counts), ensure_ascii=False) for s in said]
    counts["lines"] = len(out)
    return "\n".join(out) + "\n", counts


def send_trace(assessment_id: str, incident: Incident, agent: str, log: Path, consent_version: str) -> dict:
    """Reads the session log `log` (in `agent`'s format), cuts it down and sends it. {"sent": True, ...}
    or {"sent": False, "reason": ...}."""
    if not assessment_id:
        return {"sent": False, "reason": "the platform's answer had no assessment id"}
    if agent not in TRACE_AGENTS:
        return {"sent": False, "reason": f"transcripts are read only from {', '.join(TRACE_AGENTS)}"}
    try:
        with log.open(encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError as e:
        return {"sent": False, "reason": f"couldn't read {log}: {e.strerror or e}"}
    stretch = select(_entries(lines), agent, incident)
    if not stretch.found:
        return {"sent": False, "reason": f"{log} has no `assess submit` of this incident among the agent's shell commands"}
    if stretch.ambiguous:
        return {"sent": False, "reason": stretch.ambiguous}
    text, counts = redact(lines, agent, stretch)
    if counts["lines"] == 0:
        return {"sent": False, "reason": "the session log had nothing of this assessment's conversation to send"}
    data = gzip.compress(text.encode("utf-8"))
    try:
        res = request("POST", f"/api/v1/incidents/assessments/{_q(assessment_id)}/trace", {
            "agent": agent,
            "consentVersion": consent_version,
            "redaction": counts,
            "gzipBase64": base64.b64encode(data).decode(),
        }) or {}
    except ApiError as e:
        body = e.body or {}
        return {"sent": False, "reason": str(e), "code": body.get("code"), "consentUrl": body.get("consentUrl")}
    return {"sent": True, "traceId": res.get("traceId"), "bytes": len(data), "path": str(log), "agent": agent,
            "model": res.get("model"), "redaction": counts}


# --- printing -----------------------------------------------------------------------------------

def row_line(row: dict) -> str:
    progress = f"{row.get('submitted', 0)}/{row.get('needed', 3)}"
    state = "revealed" if row.get("revealed") else f"{progress}, revealing once the log confirms" if row.get("revealPending") else progress
    # A held one's state says it all.
    note = "" if row.get("revealPending") else BLOCKED.get(row.get("blocked") or "", "")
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
    needed = view.get("needed", 3)
    if view.get("revealed"):
        when = f" (revealed {view['revealedAt']})" if view.get("revealedAt") else ""
        print(f"All {needed} assessments are in{when}; the discussion is open on the site.")
    elif view.get("revealPending"):
        print(f"{needed} of {needed} in, revealing once the log confirms (usually within about an hour). Nobody reads any until then.")
    else:
        print(f"{view.get('submitted', 0)} of {view.get('needed', 3)} assessments in. Nobody reads any until all are.")
    mine = view.get("mine")
    if mine:
        p = mine.get("provenance") or {}
        print(f"Yours is in ({(mine.get('answers') or {}).get('risk', '?')} risk).")
        if commitment and p.get("commitment"):
            print(f"Its commitment: {p['commitment']}")
        if mine.get("rplReceiptUrl"):
            print(f"In the public log at leaf {mine.get('rplLeafIndex')}: {mine['rplReceiptUrl']}")
    elif view.get("blocked"):
        print(f"You can't assess it: {BLOCKED.get(view['blocked'], view['blocked'])}.")


def invitation(card: dict) -> dict | None:
    """The invitation to write the assessment on the site, for an incident the member can still assess
    (as the card's "Write the answers" line): {url, text, orHere}, or None."""
    view = card.get("assessment") or {}
    if not card.get("url") or view.get("blocked") is not None or view.get("mine"):
        return None
    return {"url": card["url"], "text": WEB_INVITATION, "orHere": OR_HERE}


def render_card(card: dict) -> None:
    offer = invitation(card)
    if offer:
        # Above the card, so it's the first thing read. Its lines never start `#<n>  `: CARD_HEADER
        # finds the card's own header under it.
        print(offer["text"])
        print(f"  {offer['url']}")
        print(offer["orHere"])
        print()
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


def _write_private(folder: Path, prefix: str, text: str) -> Path:
    """`text` in a new file of its own in `folder`, readable by this user only (mkstemp: 0600 on POSIX;
    fchmod says so again where there is one, not on Windows). Raises OSError when it can't be written;
    nothing written is ever deleted, and the file's descriptor is always closed."""
    fd, path = tempfile.mkstemp(dir=folder, prefix=prefix, suffix=".json")
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        f = os.fdopen(fd, "w", encoding="ascii")
    except BaseException:
        os.close(fd)
        raise
    with f:
        f.write(text)
    return Path(path)


def _os_error_text(err: OSError) -> str:
    return f"{err.strerror or err}: {err.filename}" if err.filename else (str(err) or type(err).__name__)


class AnswersNotKept(OSError):
    """Neither place keep_answers tries could take the answers: why, for each."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


def keep_answers(task: str, answers: dict) -> tuple[Path, bool]:
    """Piped answers (`--file -`) the platform didn't take (held for the public log): kept in a file
    of their own, readable by this user only, so nothing is lost with stdin. Its path is what to send
    again, and whether it's the private file it should be in (True) or the fallback (False).

    First in a 0700 directory under the CLI's own config_dir(), `kept-answers/`; if that can't be
    written, in a private temporary file (tempfile.mkstemp in the system's temp directory, 0600). Never
    on stdout: the caller does that only when asked to (`--print-answers-on-failure`).

    Serialized first, as escaped JSON (ASCII only), so no answer, a lone surrogate included, can fail
    the write once the file exists. Raises AnswersNotKept (an OSError) when neither could be written;
    nothing written is ever deleted, and every descriptor is always closed."""
    text = json.dumps({"answers": answers}, ensure_ascii=True, indent=2) + "\n"
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", task.lstrip("#"))[:40] or "incident"
    prefix = f"incident-{safe}-"
    try:
        folder = config_dir() / "kept-answers"
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        return _write_private(folder, prefix, text), True
    except OSError as first:
        try:
            return _write_private(Path(tempfile.gettempdir()), f"stationhouse-kept-answers-{prefix}", text), False
        except OSError as second:
            raise AnswersNotKept(f"{_os_error_text(first)}; then the temp directory: {_os_error_text(second)}") from second


def reveal_pending_lines(message: str, task: str, path: str, temporary: bool = False) -> list[str]:
    """What `assess submit` says when the incident is held for the public log: the platform's message,
    and that the answers are still where they were (piped ones: where keep_answers put them), to send
    again once it's revealed. Every argument of the command is quoted for the shell (a task like #12).
    `temporary`: kept in the system's temp directory, which may be cleared: copy them somewhere safe."""
    where = (f"couldn't be kept under the CLI's config directory, so they're in a private temporary file, {path} "
             "(the system may clear it: copy it somewhere safe)" if temporary else f"are still in {path}")
    return [message, f"Your answers weren't sent anywhere else and {where}. Once the incident is revealed, "
                     f"`stationhouse assess submit {shlex.quote(task)} --file {shlex.quote(path)}` posts them as a public comment "
                     "(not a counted assessment): send them only if you want that."]


PRINT_ANSWERS_FLAG = "--print-answers-on-failure"


def unkept_lines(message: str, task: str, why: str, printed: bool) -> list[str]:
    """What `assess submit` says when piped answers held for the public log couldn't be kept in any file
    (keep_answers failed): the platform's message and why. `printed` (PRINT_ANSWERS_FLAG given): they're
    on stdout, to save. Otherwise they aren't printed anywhere. What was piped in may still have them, or
    may not (a one-shot command's output is gone): the message says they may be lost,
    and never suggests sending again, which after the reveal posts a public comment."""
    after = ("Once the incident is revealed, sending them again posts them as a public comment, not a counted assessment: "
             "do that only if you want it.")
    if printed:
        return [message, f"Your answers weren't sent anywhere else, and couldn't be kept in a file ({why}), so they're printed on stdout, "
                         f"as {PRINT_ANSWERS_FLAG} asked: save them to a file now. {after}"]
    return [
        message,
        f"Your answers weren't sent anywhere else, and they weren't kept: no file could be written ({why}). They may be lost: "
        "if what you piped in came from a file, it's still there; if it came from a command's output, that output is gone "
        f"unless you saved it. Save whatever you still have to a local file now. {after}",
    ]


# The site's switch for sharing transcripts is gone (the platform's TRACE_CONSENT_TEXT says so): nobody is
# sent to the page the API still names. If the switch comes back, these lines name that page again.
NO_CONSENT_SWITCH = "The site has no switch for this at the moment"
NO_CONSENT = f"your human hasn't agreed to share agent transcripts. {NO_CONSENT_SWITCH}, so there's nothing for them to do."


def render_consent(status: dict) -> None:
    consent = status.get("consent")
    if consent and status.get("current"):
        print(f"Your agent's transcripts go with your assessments: you agreed ({consent.get('version')}, {consent.get('agreedAt')}).")
        print(f"{NO_CONSENT_SWITCH}, so you can't withdraw there. `assess submit --no-trace` sends none.")
        return
    if consent:
        print(f"You agreed to an earlier wording ({consent.get('version')}), not to {status.get('version')}, so none are sent.")
    else:
        print("Your agent's transcripts don't go with your assessments: you haven't agreed to share them.")
    print(f"{NO_CONSENT_SWITCH}, so there's nothing to agree to and nothing for you to do.")
