"""Blinded incident assessments (`stationhouse assess`): three people assess each incident without
seeing each other's work, and nobody reads any of them until all three are in. A contributor's coding
agent can do the work from here; the contributor stays the author.

  GET  /api/v1/incidents                                   -> {incidents, form}
  POST /api/v1/incidents/next                              -> {incident | null, holdMinutes}
  GET  /api/v1/incidents/<task>                            -> {incident}
  POST /api/v1/incidents/<task>/assessment                 {answers, agent?, agentName?, model?}
  POST /api/v1/incidents/assessments/<id>/trace            {agent, consentVersion, redaction, gzipBase64}

The transcript of the agent that helped is sent with an assessment only once the human has agreed,
in a terminal (`assess consent`), never on an agent's say-so: their answer is kept in settings.json.
"""
import base64
import gzip
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path

from . import traces
from .client import ApiError, request
from .store import load_settings, save_settings

CONSENT_VERSION = "incident-trace-consent-v1"
CONSENT_KEY = "incident_trace_consent_version"
AGENTS = ("claude-code", "codex", "other", "none")
BLOCKED = {
    "submitted": "you've assessed it",
    "closed": "not taking assessments",
    "join": "join the project to assess",
    "github": "connect GitHub on your profile to assess",
    "github-used": "your GitHub account has assessed it",
    "sign-in": "sign in to assess",
}
CONSENT_TEXT = """\
When a coding agent helps you write an incident assessment, Station House can keep a copy of that
agent's transcript beside it: how the assessment was worked out. Before it's sent, the CLI cuts it
down to the conversation (no file contents, no tool output) and removes anything that looks like a
key, token or email; the platform scrubs it again. Only Station House admins can read it.

If you agree, every assessment you submit from this computer sends its transcript, unless you pass
--no-trace. You can withdraw any time: stationhouse assess consent --withdraw"""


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


# --- consent ------------------------------------------------------------------------------------

def consent() -> str | None:
    """The consent the human gave in a terminal (its version), or None."""
    value = load_settings().get(CONSENT_KEY)
    return value if isinstance(value, str) and value else None


def set_consent(agreed: bool) -> None:
    settings = load_settings()
    if agreed:
        settings[CONSENT_KEY] = CONSENT_VERSION
    else:
        settings.pop(CONSENT_KEY, None)
    save_settings(settings)


def typing_person() -> bool:
    """Both ends are a terminal: a person is there to answer, not an agent's shell."""
    return sys.stdin.isatty() and sys.stdout.isatty()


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


# --- the agent and its transcript ----------------------------------------------------------------

def detect_agent() -> str | None:
    """The coding agent this runs under, from what it sets in its shell: Claude Code sets CLAUDECODE=1;
    Codex runs its commands with CODEX_SANDBOX (or CODEX_SANDBOX_NETWORK_DISABLED) set."""
    if os.environ.get("CLAUDECODE") == "1":
        return "claude-code"
    if os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED"):
        return "codex"
    return None


def find_log(needles: list[str], cwd) -> tuple[Path, str] | None:
    """(log file, agent) for the newest Claude Code or Codex session log that mentions any of `needles`
    (the incident's task id, or the commands that named it): as traces.find_log does for a design session."""
    candidates = [(p, "claude-code") for p in traces.claude_code_dir(cwd).glob("*.jsonl")]
    codex = Path.home() / ".codex" / "sessions"
    if codex.is_dir():
        candidates += [(p, "codex") for p in codex.rglob("rollout-*.jsonl")]
    for path, agent in sorted(candidates, key=lambda c: c[0].stat().st_mtime, reverse=True)[:200]:
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                if any(any(n in line for n in needles) for line in f):
                    return path, agent
        except OSError:
            continue
    return None


def stretch(lines: list[str], needles: list[str]) -> list[str]:
    """The lines from the `assess next` or `assess show` that started the work on this incident (or its
    first mention) to its last mention: this assessment, not whatever else the agent session did."""
    marks = [i for i, line in enumerate(lines) if any(n in line for n in needles)]
    if not marks:
        return []
    starts = [i for i, line in enumerate(lines[: marks[0] + 1]) if re.search(r"assess (?:next|show)", line)]
    return lines[(starts[-1] if starts else marks[0]): marks[-1] + 1]


def redact(lines: list[str], needles: list[str]) -> tuple[str, dict]:
    """The assessment's stretch of the transcript, cut down to the conversation and scrubbed, with counts."""
    counts: dict = {}
    kept = stretch(lines, needles)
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


def send_trace(assessment_id: str, needles: list[str], cwd, agreed: str) -> dict:
    """Finds, redacts and sends the transcript. {"sent": True, ...} or {"sent": False, "reason": ...}."""
    found = find_log(needles, cwd)
    if not found:
        return {"sent": False, "reason": "No Claude Code or Codex session log here mentions this incident."}
    log, agent = found
    text, counts = redact(log.read_text(encoding="utf-8", errors="replace").splitlines(), needles)
    if counts["lines"] == 0:
        return {"sent": False, "reason": "The session log had nothing of this assessment to send."}
    data = gzip.compress(text.encode("utf-8"))
    try:
        res = request("POST", f"/api/v1/incidents/assessments/{_q(assessment_id)}/trace", {
            "agent": agent,
            "consentVersion": f"{agreed}:cli-tty",
            "redaction": counts,
            "gzipBase64": base64.b64encode(data).decode(),
        }) or {}
    except ApiError as e:
        return {"sent": False, "reason": str(e), "code": (e.body or {}).get("code")}
    return {"sent": True, "traceId": res.get("traceId"), "bytes": len(data), "path": str(log), "redaction": counts}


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


def render_view(view: dict) -> None:
    if view.get("revealed"):
        print(f"All {view.get('needed', 3)} assessments are in; the discussion is open on the site.")
    else:
        print(f"{view.get('submitted', 0)} of {view.get('needed', 3)} assessments in. Nobody reads any until all are.")
    mine = view.get("mine")
    if mine:
        p = mine.get("provenance") or {}
        print(f"Yours is in ({(mine.get('answers') or {}).get('risk', '?')} risk).")
        if p.get("commitment"):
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
