"""What's taken out of an agent's transcript before it's sent (design_trace.py, assess.py), and out of the
files a design round sends (wizard.py): anything that looks like a key, token or email.
The platform's design-traces.ts runs the same secret patterns again on arrival.
"""
import re

TEXT_LIMIT = 20_000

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
    # GitHub's newer tokens hold a JWT (ghs_<App ID>_<JWT>, about 520 characters: the App installation tokens since April 2026, the
    # others may follow), so dots, dashes and more underscores: GitHub's own pattern for both forms, but for a last dot, a sentence's.
    re.compile(r"\bgh[pousr]_[A-Za-z0-9._-]{35,}[A-Za-z0-9_-]"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bcfat_[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b[Bb]earer\s+[A-Za-z0-9._~+/=-]{20,}"),
    # A password in a URL (postgres://user:password@host), and HTTP Basic credentials.
    re.compile(r"://[^\s/:@\"']*:(?P<v>[^\s/@\"']+)@"),
    re.compile(r"\bauthorization\\*[\"']?\s*[:=]\s*\\*[\"']?basic\s+(?P<v>[A-Za-z0-9+/=_-]{6,})", re.I),
    # A JWT, after an underscore too (a prefix we don't know).
    re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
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
