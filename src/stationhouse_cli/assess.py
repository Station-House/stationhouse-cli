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


# --- finding the transcript ----------------------------------------------------------------------

def mention_pattern(task: str, task_id: str | None) -> re.Pattern:
    """What marks this incident in a transcript: its task's id, or the commands that named it by number
    (`assess show 12`, `assess submit #12`), whole numbers only, so 1 never matches 12."""
    parts = []
    for ident in sorted({t for t in (task, task_id) if t and UUID.match(t)}):
        parts.append(re.escape(ident))
    number = task.lstrip("#") if task.lstrip("#").isdigit() else None
    if number:
        parts.append(rf"assess\s+(?:show|submit)\s+#?{number}(?!\d)")
    return re.compile("|".join(parts) or r"(?!)")


def _mentions(path: Path, pattern: re.Pattern) -> bool:
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            return any(pattern.search(line) for line in f)
    except OSError:
        return False


def _newest(paths) -> list[Path]:
    def mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return 0
    return sorted(paths, key=mtime, reverse=True)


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
    logs = _newest(brain.glob("*/.system_generated/logs/transcript_full.jsonl"))[:200]
    here = str(Path(cwd).resolve())
    return sorted(logs, key=lambda p: here not in antigravity_workspaces(home, p.parents[2].name))


def pi_logs(home: Path, cwd) -> list[Path]:
    """pi's sessions for this directory: ~/.pi/agent/sessions/--<path, / as ->--/*.jsonl, newest first."""
    slug = "--" + re.sub(r"[/\\:]", "-", re.sub(r"^[/\\]", "", str(Path(cwd).resolve()))) + "--"
    return _newest((home / ".pi" / "agent" / "sessions" / slug).glob("*.jsonl"))


def candidates(agent: str, session_id: str | None, home: Path, cwd) -> list[tuple[Path, str]]:
    """(log, agent) to look in, newest first: the agent this runs under's own, else every one we know."""
    finders = {
        "claude-code": lambda: claude_code_logs(home, cwd, session_id),
        "codex": lambda: codex_logs(home, cwd),
        "antigravity": lambda: antigravity_logs(home, cwd),
        "pi": lambda: pi_logs(home, cwd),
    }
    chosen = [agent] if agent in finders else list(finders)
    return [(path, name) for name in chosen for path in finders[name]()][:200]


def find_log(pattern: re.Pattern, agent: str, session_id: str | None, cwd, home: Path | None = None) -> tuple[Path, str] | None:
    """(log, agent) of the newest transcript that mentions the incident. With the exact session named
    (Claude Code's), only that one."""
    for path, name in candidates(agent, session_id, home or Path.home(), cwd):
        if _mentions(path, pattern):
            return path, name
    return None


def stretch(lines: list[str], pattern: re.Pattern) -> list[str]:
    """The lines from the `assess next` or `assess show` that started the work on this incident (or its
    first mention) to its last mention: this assessment, not whatever else the agent session did."""
    marks = [i for i, line in enumerate(lines) if pattern.search(line)]
    if not marks:
        return []
    starts = [i for i, line in enumerate(lines[: marks[0] + 1]) if re.search(r"assess (?:next|show)", line)]
    return lines[(starts[-1] if starts else marks[0]): marks[-1] + 1]


def redact(lines: list[str], pattern: re.Pattern) -> tuple[str, dict]:
    """The assessment's stretch of the transcript, cut down to the conversation and scrubbed, with counts."""
    counts: dict = {}
    kept = stretch(lines, pattern)
    counts["linesOutside"] = len(lines) - len(kept)
    out = []
    for line in kept:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            counts["unreadableLines"] = counts.get("unreadableLines", 0) + 1
            continue
        out.append(json.dumps(traces._cut(entry, counts), ensure_ascii=False))  # noqa: SLF001
    text, secrets = traces.scrub("\n".join(out) + "\n")
    counts["secrets"] = secrets
    counts["lines"] = len(out)
    return text, counts


def send_trace(assessment_id: str, pattern: re.Pattern, agent: str, session_id: str | None, cwd, consent_version: str) -> dict:
    """Finds, redacts and sends the transcript. {"sent": True, ...} or {"sent": False, "reason": ...}."""
    if not assessment_id:
        return {"sent": False, "reason": "the platform's answer had no assessment id"}
    found = find_log(pattern, agent, session_id, cwd)
    if not found:
        return {"sent": False, "reason": "no coding agent's session log here mentions this incident"}
    log, log_agent = found
    text, counts = redact(log.read_text(encoding="utf-8", errors="replace").splitlines(), pattern)
    if counts["lines"] == 0:
        return {"sent": False, "reason": "the session log had nothing of this assessment to send"}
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
