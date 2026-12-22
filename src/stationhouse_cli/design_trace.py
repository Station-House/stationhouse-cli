"""The coding agent's transcript of a design review, shared when the review is finalized unless its owner
turned that off on the review's page (docs/design-wizard.md, "Transcripts").

Nothing here asks: `design_start` and `design start` give the notice (TRACE_NOTICE) and tell the platform so,
and it takes a transcript under it only for a review opened that way, finalized, and not turned off. The
session says which (`transcriptSharing`), so nothing is read or sent otherwise.

Which log: the one named, or, under Claude Code, exactly the session it names itself; nothing is searched
for. What's sent is the review's stretch of it (`review_stretch`: any doubt about where that is, and nothing
goes), and of that only what the contributor and the agent wrote to each other, as for an incident
assessment (assess.redact).
"""
import base64
import gzip
import json
import os
import re
from pathlib import Path

from . import assess
from .client import ApiError, request

# The harnesses whose logs name each tool call and pair it with its result, which finding the review needs.
AGENTS = ("claude-code", "codex")
# Both the platform's (src/lib/design-transcripts.ts): other wording, or sending more, is a new version there and here.
TRACE_NOTICE_VERSION = "design-trace-notice-v1"
TRACE_NOTICE = (
    "When this review is finalized, your coding agent shares its transcript of the review with Station House: everything "
    "you and the agent wrote to each other in that session from when the review started until it was finalized, including "
    "anything quoted or pasted in it, and the model it ran. Tool calls, tool output and attached files aren't sent, and "
    "keys, tokens and email addresses are removed where they can be recognized. Only Station House admins can read it."
)
# Read from raw JSON lines, where an escaped newline before an id is a letter: so nothing is asked of what comes before.
SESSION_ID = re.compile(r"ds_[A-Za-z0-9]{22}(?![A-Za-z0-9])")
# The wizard's tools as harnesses name them: the plugin's design_start, the hosted server's design.start, after any prefix.
_TOOL = re.compile(r"(?:^|[^A-Za-z0-9])(design[._](?:start|finalize)|intent[._]status)$")

def notice(session: dict) -> str | None:
    """The notice for a review whose transcript will be shared, and how to turn that off; None for any other."""
    if session.get("transcriptSharing") != "on":
        return None
    return f"{TRACE_NOTICE} To keep it private, turn sharing off at {session.get('answerUrl')}."


class _Call:
    """One run of a step of the wizard's in a log: at entry `line`, and its result's entry and text once in."""

    def __init__(self, line: int, step: str):
        self.line, self.step, self.result_line, self.result = line, step, None, None


def _step(name, given) -> str | None:
    """The step a tool call runs: one of the wizard's tools by name, or the CLI's command in a shell tool."""
    tool = _TOOL.search(name) if isinstance(name, str) else None
    if tool:
        return "answer" if tool.group(1).startswith("intent") else re.split(r"[._]", tool.group(1))[1]
    if name != "Bash" and name not in assess.CODEX_SHELLS:
        return None
    args = assess._arguments(given)
    return _command_step(args["command"] if args.get("command") is not None else args.get("cmd"))


def _command_step(command) -> str | None:
    """The step a shell command runs: `stationhouse design start` or `finalize`, by itself or as one of a few
    joined by && or ;. Read word by word, as assess.command_marker does, so a command only quoted (in a
    heredoc, an echo, a commit message) isn't one, nor one asking for --help."""
    if isinstance(command, list) and all(isinstance(word, str) for word in command):
        # Codex's usual shape: ["bash", "-lc", "<the command line>"].
        if len(command) == 3 and os.path.basename(command[0]) in ("bash", "sh", "zsh") and re.fullmatch(r"-[a-z]*c[a-z]*", command[1]):
            return _command_step(command[2])
        runs = [command]  # Run with no shell: its words are only words.
    else:
        runs = [[]]
        for word in (assess._tokens(command) if isinstance(command, str) else None) or []:
            if word in ("&&", ";"):
                runs.append([])
            else:
                runs[-1].append(word)
    for argv in runs:
        # What its output is piped to, or runs if it fails (`| tail`, `|| true`), doesn't change that it ran.
        argv = argv[: next((n for n, word in enumerate(argv) if word in ("|", "||")), len(argv))]
        argv = assess._without_redirections(argv) or []
        if not argv or os.path.basename(argv[0]) not in assess.PROGRAMS or {"-h", "--help", "&"} & set(argv):
            continue
        rest = [word for word in argv[1:] if word != "--json"]
        if rest[:1] == ["design"] and rest[1:2] in (["start"], ["finalize"]):
            return rest[1]
    return None


def _calls(entries: list, agent: str) -> list[_Call]:
    """The wizard's steps the agent ran, in order, each paired with its result by the harness's own id.
    Never what a file, a tool's input or anyone's prose says; nor a subagent's, which isn't this conversation."""
    calls, by_id = [], {}

    def called(line, ident, name, given):
        step = _step(name, given)
        if step:
            calls.append(_Call(line, step))
            by_id[ident] = calls[-1]

    def answered(line, ident, output):
        call = by_id.get(ident)
        if ident is not None and call is not None and call.result is None:
            call.result_line, call.result = line, output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)

    for line, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        if agent == "claude-code":
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    called(line, block.get("id"), block.get("name"), block.get("input"))
                elif isinstance(block, dict) and block.get("type") == "tool_result":
                    answered(line, block.get("tool_use_id"), block.get("content"))
        else:
            item = assess._codex_item(entry)
            ident = item.get("call_id") or item.get("id")
            if item.get("type") == "local_shell_call":
                called(line, ident, "local_shell", item.get("action"))
            elif item.get("type") in ("function_call", "custom_tool_call"):
                called(line, ident, item.get("name"), item.get("arguments") if item.get("arguments") is not None else item.get("input"))
            elif item.get("type") in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                answered(line, item.get("call_id"), item.get("output"))
    return calls


def review_stretch(lines: list[str], session_id: str, agent: str, finalizing: bool = False) -> assess.Stretch:
    """The review's part of a session's log, both ends tied to this review and no other:

    - It starts at the call whose own result gave this session's id or, for a review started in another
      agent session, at the first mention of it here.
    - It ends at the first result that says this review is finalized (its `Design-Session:` line, from a
      finalize or, on the hosted server, the intent's status); or, `finalizing`, now: this runs inside it.

    Nothing is sent (`ambiguous`) when no such end is there; when it's finalized again after a small edit,
    since what was said after the first time may be about anything; or when another review comes up in
    between: that one's conversation isn't this one's to share, whatever its owner chose."""
    mentions = [i for i, line in enumerate(lines) if session_id in line]
    if not mentions:
        return assess.Stretch(found=False)
    calls = _calls(assess._entries(lines), agent)
    start = next((c.line for c in calls if c.step == "start" and c.result_line == mentions[0]), mentions[0])
    marker = re.compile(rf"Design-Session: {re.escape(session_id)}(?![A-Za-z0-9])")
    finalized = next((c.result_line for c in calls if c.step != "start" and c.result is not None and marker.search(c.result)), None)
    if finalizing and finalized is not None:
        return assess.Stretch(ambiguous="its transcript goes only up to the first time it was finalized")
    if not finalizing and finalized is None:
        return assess.Stretch(ambiguous="the session's log doesn't show this review being finalized")
    end = len(lines) - 1 if finalized is None else finalized
    others = {found for line in lines[start: end + 1] for found in SESSION_ID.findall(line)} - {session_id}
    if others:
        return assess.Stretch(ambiguous="another design review came up in the middle of this one")
    return assess.Stretch(start, end)


def share(session: dict, agent: str | None = None, log: str | None = None, finalizing: bool = False) -> dict:
    """Shares the review's transcript if its owner left that on: {"sent": True, ...} or {"sent": False,
    "reason": ...}. `finalizing`: run from inside the finalize, which it never fails: whatever goes wrong
    is the reason."""
    try:
        return _share(session, agent, log, finalizing)
    except ApiError as e:
        return {"sent": False, "reason": str(e)}
    except Exception as e:  # noqa: BLE001 - the design is finalized whatever happens here
        return {"sent": False, "reason": f"the transcript couldn't be read: {e or type(e).__name__}"}


def _share(session: dict, agent: str | None, log: str | None, finalizing: bool) -> dict:
    if session.get("transcriptSharing") == "off":
        return {"sent": False, "reason": "sharing is turned off for this review"}
    if session.get("transcriptSharing") != "on":
        return {"sent": False, "reason": "this review was opened without the transcript notice"}
    if not session.get("finalizedAt"):
        return {"sent": False, "reason": "the review isn't finalized yet"}
    detected, own_session = assess.detect_agent(os.environ, assess.parent_process, os.getpid())
    agent = agent or detected
    if agent not in AGENTS:
        return {"sent": False, "reason": "no coding agent whose transcript the CLI reads was detected"}
    if log:
        path = Path(log).expanduser()
    elif agent == "claude-code" and detected == agent:
        path = assess.claude_code_log(Path.home(), own_session)
        if path is None:
            return {"sent": False, "reason": "Claude Code's log of this session wasn't found"}
    else:
        return {"sent": False, "reason": f"only a Claude Code session's own log is found by itself; for {agent}'s: stationhouse design attach-trace --file <its session log> --agent {agent}"}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    stretch = review_stretch(lines, session["id"], agent, finalizing)
    if not stretch.found:
        return {"sent": False, "reason": f"{path} doesn't mention this review"}
    if stretch.ambiguous:
        return {"sent": False, "reason": stretch.ambiguous}
    text, counts = assess.redact(lines, agent, stretch)
    # Codex's log can give the model's line alone.
    if '"text": ' not in text:
        return {"sent": False, "reason": "the session's log had nothing of this review's conversation"}
    data = gzip.compress(text.encode("utf-8"))
    res = request("POST", f"/api/v1/design/sessions/{session['id']}/traces", {
        "agent": agent,
        "consentVersion": TRACE_NOTICE_VERSION,
        "redaction": counts,
        "gzipBase64": base64.b64encode(data).decode(),
    }) or {}
    return {"sent": True, "traceId": res.get("traceId"), "bytes": len(data), "path": str(path), "agent": agent, "redaction": counts}


def outcome_line(shared: dict) -> str:
    if shared["sent"]:
        return f"Transcript shared ({shared['bytes']} bytes gzipped, {shared['redaction'].get('secrets', 0)} keys/tokens/emails removed)."
    return f"Transcript not shared: {shared['reason'].rstrip('.')}."
