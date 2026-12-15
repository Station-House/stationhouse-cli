"""Opt-in agent transcripts for a design session (`stationhouse design attach-trace`, or the consent
question after design_finalize). Finds the coding agent's session log that mentions the design
session, keeps only the stretch from `design_start` to the last mention of the session, cuts it down
to the conversation (no file contents, no tool output), removes anything that looks like a key, token
or email, and uploads it gzipped. Only Station House admins can read it.
The platform's design-traces.ts runs the same secret patterns again on arrival.
"""
import base64
import gzip
import json
import re
from pathlib import Path

from .client import request

CONSENT_VERSION = "trace-consent-v1"
TEXT_LIMIT = 20_000
TOOL_INPUT_LIMIT = 2_000
TOOL_RESULT = "[tool output removed]"
# Claude Code keeps whole file contents and command output here; the conversation doesn't need them.
DROP_KEYS = {"toolUseResult", "snapshot", "file", "originalFile", "structuredPatch"}

# A NAME_KEY=value / "api_key": "value" pair: the name (any word holding KEY, TOKEN, SECRET, PASSWORD,
# PASSWD or CREDENTIAL), its closing quote if any (JSON-escaped too), `:` or `=`, then the whole value:
#  - quoted in JSON-escaped double quotes, inside a JSON string ({\"api_key\":\"value\"}, or escaped
#    twice, \\\"), to the quote escaped as its opening one was, its more-escaped quotes inside it;
#  - quoted in double or single quotes, to the quote that closes it or the line's end, spaces and
#    backslash escapes (\" \' \\) inside it, a single quote after any backslashes an escaped one; a "
#    that only closes a JSON string the pair ends ("…token: ", "next": …) is no value's;
#  - unquoted: 8 or more characters up to a space, quote, comma or }, a backslash and the character after
#    it counting as one (PASSWORD=abc\defgh12345).
# Each quote that closes a value is kept, so JSON around it stays JSON. Same as src/lib/design-traces.ts;
# cli/tests/fixtures/secret-scrub.json holds the cases both are tested on.
KEY_VALUE = (
    r"""\b[A-Za-z_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)[A-Za-z_]*(?:\\*["'])?\s*[:=]\s*"""
    r"""(?:(\\+)"(?P<v1>(?:(?!\1")(?:\\+[^\\\n]|[^"\\\n]))+)"""
    r"""|"(?!\s*(?:[,:]\s*"|[}\]]))(?P<v2>(?:\\[^\n]|[^"\\\n])+)"""
    r"""|'(?!"\s*[,:}\]])(?P<v3>(?:\\+'|\\[^\n]|[^'\\\n])+)"""
    r"""|(?P<v4>(?:\\[^"'\n]|[^\s"'\\,}]){8,}))"""
)

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\bre_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bcfat_[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b[Bb]earer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    # NAME_KEY=value pairs, the simple form: an unquoted or once-quoted run of 8+ characters after the
    # name. Its matches are redacted beside KEY_VALUE's (scrub takes the union), so the scrub never
    # takes out less than this simpler pattern did (a value KEY_VALUE misreads, e.g. after a quoted
    # Windows path ending in a backslash, or in escaped single quotes, is still caught). Same as
    # src/lib/design-traces.ts.
    # Only the value (group v) is redacted, never the name or the separator, so JSON stays JSON.
    re.compile(r"\b[A-Za-z_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)[A-Za-z_]*\\*[\"']?\s*[:=]\s*\\*[\"']?(?P<v>[^\s\"'\\,}]{8,})", re.I),
    # NAME_KEY=value / "api_key": "value" pairs, whatever the value looks like (KEY_VALUE).
    re.compile(KEY_VALUE, re.I),
    # Long hex strings (signatures, digests and keys printed as hex, e.g. a URL's sig=; also catches
    # commitment hashes and salts quoted in the conversation, which is harmless).
    re.compile(r"\b(?=[0-9]*[A-Fa-f])[0-9A-Fa-f]{32,}\b"),
    # Long random-looking strings (keys printed with no recognisable prefix, e.g. by a keychain lookup).
    re.compile(r"\b(?=[A-Za-z0-9_+/=-]{32,}\b)(?=\S*[A-Z])(?=\S*[a-z])(?=\S*\d)[A-Za-z0-9_+/=-]{32,}\b"),
]


def _value_span(m: re.Match) -> tuple[int, int]:
    """A key=value match's value alone (its first matched group named v…), else the whole match."""
    for name in m.re.groupindex:
        if name.startswith("v") and m.group(name) is not None:
            return m.span(name)
    return m.span()


def scrub(text: str) -> tuple[str, int]:
    """Every pattern is matched against the text as given, and the union of what they match is
    redacted (a key=value pattern's value group alone), overlapping or touching spans as one
    [REDACTED]. So no pattern's reading of a value can hide another pattern's match
    (src/lib/design-traces.ts does the same). The count is the spans."""
    spans = sorted(
        _value_span(m)
        for pattern in SECRET_PATTERNS
        for m in pattern.finditer(text)
        if m.end() > m.start()
    )
    # A value already redacted (a second pass over scrubbed text) is neither taken again nor counted.
    spans = [(start, end) for start, end in spans if text[start:end] != "[REDACTED]"]
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    out, last = [], 0
    for start, end in merged:
        out += [text[last:start], "[REDACTED]"]
        last = end
    out.append(text[last:])
    return "".join(out), len(merged)


def claude_code_dir(cwd) -> Path:
    """Where Claude Code keeps a project's session logs: ~/.claude/projects/<path with / and . as ->."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))
    return Path.home() / ".claude" / "projects" / slug


def find_log(session_id: str, cwd) -> tuple[Path, str] | None:
    """(log file, agent) for the newest Claude Code or Codex session log that mentions the design session."""
    candidates = [(p, "claude-code") for p in claude_code_dir(cwd).glob("*.jsonl")]
    codex = Path.home() / ".codex" / "sessions"
    if codex.is_dir():
        candidates += [(p, "codex") for p in codex.rglob("rollout-*.jsonl")]
    for path, agent in sorted(candidates, key=lambda c: c[0].stat().st_mtime, reverse=True)[:200]:
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                if any(session_id in line for line in f):
                    return path, agent
        except OSError:
            continue
    return None


def _cut(value, counts: dict, in_tool_result=False):
    if isinstance(value, dict):
        if value.get("type") in ("tool_result", "function_call_output"):
            counts["toolResultsDropped"] = counts.get("toolResultsDropped", 0) + 1
            return {"type": value["type"], "content": TOOL_RESULT}
        out = {}
        tool_result = False
        for k, v in value.items():
            if k in DROP_KEYS:
                counts["droppedFields"] = counts.get("droppedFields", 0) + 1
                continue
            if value.get("type") in ("tool_use", "function_call") and k in ("input", "arguments"):
                text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                if len(text) > TOOL_INPUT_LIMIT:
                    counts["toolInputsTrimmed"] = counts.get("toolInputsTrimmed", 0) + 1
                out[k] = text[:TOOL_INPUT_LIMIT]
                continue
            out[k] = _cut(v, counts, in_tool_result or tool_result)
        return out
    if isinstance(value, list):
        return [_cut(v, counts, in_tool_result) for v in value]
    if isinstance(value, str) and len(value) > TEXT_LIMIT:
        counts["textsTrimmed"] = counts.get("textsTrimmed", 0) + 1
        return value[:TEXT_LIMIT] + " [...]"
    return value


def design_stretch(lines: list[str], session_id: str | None) -> list[str]:
    """The lines from the first `design_start` (or mention of the session) to the last mention of the
    session: the design conversation, not whatever else happened in that agent session."""
    if not session_id:
        return lines
    marks = [i for i, l in enumerate(lines) if session_id in l]
    if not marks:
        return lines
    starts = [i for i, l in enumerate(lines[: marks[0] + 1]) if "design_start" in l or "design start" in l]
    return lines[(starts[-1] if starts else marks[0]): marks[-1] + 1]


def redact(lines, session_id: str | None = None) -> tuple[str, dict]:
    """The design stretch of the transcript, cut down and scrubbed, as JSONL, with counts of what was removed."""
    counts: dict = {}
    out = []
    lines = list(lines)
    kept = design_stretch(lines, session_id)
    counts["linesOutsideDesign"] = len(lines) - len(kept)
    for line in kept:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            counts["unreadableLines"] = counts.get("unreadableLines", 0) + 1
            continue
        out.append(json.dumps(_cut(entry, counts), ensure_ascii=False))
    text, secrets = scrub("\n".join(out) + "\n")
    counts["secrets"] = secrets
    counts["lines"] = len(out)
    return text, counts


def preview(text: str, lines: int = 12) -> str:
    """A readable glimpse: the first few user and assistant messages."""
    shown = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
        role = msg.get("role") or entry.get("type")
        content = msg.get("content")
        if isinstance(content, list):
            content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            shown.append(f"{role}: {content.strip()[:200]}")
        if len(shown) >= lines:
            break
    return "\n".join(shown)


def prepare(session_id: str, cwd, path: str | None = None) -> dict:
    """{path, agent, text, counts} for the transcript to attach (redacted, not yet sent)."""
    if path:
        found = (Path(path).expanduser(), "codex" if "/.codex/" in str(path) else "claude-code" if "/.claude/" in str(path) else "other")
    else:
        found = find_log(session_id, cwd)
        if not found:
            raise FileNotFoundError(f"No Claude Code or Codex session log here mentions {session_id}. Pass --file.")
    log, agent = found
    text, counts = redact(log.read_text(encoding="utf-8", errors="replace").splitlines(), session_id)
    return {"path": str(log), "agent": agent, "text": text, "counts": counts}


def upload(session_id: str, prepared: dict, consent: str) -> dict:
    data = gzip.compress(prepared["text"].encode("utf-8"))
    res = request("POST", f"/api/v1/design/sessions/{session_id}/traces", {
        "agent": prepared["agent"],
        "consentVersion": f"{CONSENT_VERSION}:{consent}",
        "redaction": prepared["counts"],
        "gzipBase64": base64.b64encode(data).decode(),
    })
    return {"traceId": (res or {}).get("traceId"), "bytes": len(data), "path": prepared["path"], "redaction": prepared["counts"]}


def attach(session_id: str, cwd, consent: str, path: str | None = None) -> dict:
    """Prepare and upload in one step, for callers that already asked the contributor."""
    return upload(session_id, prepare(session_id, cwd, path), consent)
