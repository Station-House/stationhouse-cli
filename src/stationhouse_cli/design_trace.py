"""The coding agent's transcript of a design review, shared when the review is finalized unless its owner
turned that off on the review's page (docs/design-wizard.md, "Transcripts").

Nothing here asks: `design_start` and `design start` give the notice (TRACE_NOTICE), and the platform takes
a transcript under it only for a review opened with it, finalized, and not turned off. The session says
which (`transcriptSharing`), so nothing is read or sent otherwise.

Which log: the one named, or, under Claude Code, exactly the session it names itself; nothing is searched
for. What's sent is the review's stretch of it (`review_stretch`), and of that only what the contributor
and the agent wrote to each other, as for an incident assessment (assess.redact).
"""
import base64
import gzip
import json
import os
import re
from pathlib import Path

from . import assess
from .client import ApiError, request

# Both the platform's (src/lib/design-transcripts.ts): other wording, or sending more, is a new version there and here.
TRACE_NOTICE_VERSION = "design-trace-notice-v1"
TRACE_NOTICE = (
    "When this review is finalized, your coding agent shares its transcript of the review with Station House: the messages "
    "you and the agent wrote to each other from when the review started until it was finalized, and the model it ran. No tool "
    "calls, tool output or attached files are sent, and anything that looks like a key, token or email address is removed. "
    "Only Station House admins can read it."
)
_RUNS = r"\b(?:stationhouse|sth)\b[^\n]*\bdesign\s+"


def notice(session: dict) -> str | None:
    """The notice for a review whose transcript will be shared, and how to turn that off; None for any other."""
    if session.get("transcriptSharing") != "on":
        return None
    return f"{TRACE_NOTICE} To keep it private, turn sharing off at {session.get('answerUrl')}."


def _calls(value):
    """Every tool call in a transcript entry, as (name, its input as text): any harness's, by its shape."""
    if isinstance(value, dict):
        given = next((value[k] for k in ("input", "arguments", "args") if k in value), None)
        if isinstance(value.get("name"), str) and given is not None:
            yield value["name"], given if isinstance(given, str) else json.dumps(given, ensure_ascii=False)
            return
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from _calls(item)


def _runs(entry, step: str) -> bool:
    """Whether an entry calls the wizard's `step`: its tool (the plugin's design_start, the hosted
    server's design.start, whatever the harness puts before it) or the CLI's command."""
    return any(re.search(rf"(?:^|[^A-Za-z])design[._]{step}$", name) or re.search(rf"{_RUNS}{step}\b", given) for name, given in _calls(entry))


def review_stretch(lines: list[str], session_id: str) -> assess.Stretch:
    """The review's part of a session's log: from the call that started it (or, for one started in another
    session, the first mention of it) to its last finalize, and that call's answer if it's in yet."""
    mentions = [i for i, line in enumerate(lines) if session_id in line]
    if not mentions:
        return assess.Stretch(found=False)
    entries = assess._entries(lines)
    start = next((i for i in range(mentions[0], -1, -1) if _runs(entries[i], "start")), mentions[0])
    finalized = next((i for i in range(len(lines) - 1, start - 1, -1) if _runs(entries[i], "finalize")), None)
    if finalized is None:
        return assess.Stretch(start, mentions[-1])
    return assess.Stretch(start, next((i for i in mentions if i >= finalized), finalized))


def share(session: dict, agent: str | None = None, log: str | None = None) -> dict:
    """Shares the review's transcript if its owner left that on: {"sent": True, ...} or {"sent": False,
    "reason": ...}. Never fails the finalize it follows: whatever goes wrong is the reason."""
    try:
        return _share(session, agent, log)
    except ApiError as e:
        return {"sent": False, "reason": str(e)}
    except (OSError, ValueError) as e:
        return {"sent": False, "reason": f"the transcript couldn't be read: {e}"}


def _share(session: dict, agent: str | None, log: str | None) -> dict:
    if session.get("transcriptSharing") != "on":
        return {"sent": False, "reason": "sharing is off for this review"}
    if not session.get("finalizedAt"):
        return {"sent": False, "reason": "the review isn't finalized yet"}
    detected, own_session = assess.detect_agent(os.environ, assess.parent_process, os.getpid())
    agent = agent or detected
    if agent not in assess.TRACE_AGENTS:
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
    stretch = review_stretch(lines, session["id"])
    if not stretch.found:
        return {"sent": False, "reason": f"{path} doesn't mention this review"}
    text, counts = assess.redact(lines, agent, stretch)
    if counts["lines"] == 0:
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
