"""Step 1 of `stationhouse login`: connect the member's coding agents to the hosted MCP server, which
is taking over from this CLI (docs/adr/0004-hosted-mcp-replaces-the-cli.md). Each agent adds the server
and signs in with its own `mcp` commands: its token is its own, and the CLI never sees it."""
import json
import shutil
import subprocess
import sys

from . import config
from .store import load_settings, save_settings

NAME = "stationhouse"
ABSENT, SIGNED_OUT, CONNECTED, OTHER = "absent", "signed out", "connected", "other"


def mcp_url() -> str:
    return f"{config.DEFAULT_API_URL}/mcp"


def _read(*argv) -> subprocess.CompletedProcess | None:
    """An agent's answer to a question about its settings; None when it gave none."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _run(*argv) -> bool:
    """Runs an agent's own command in the member's terminal: it opens their browser and waits."""
    try:
        return subprocess.run(argv).returncode == 0
    except (OSError, KeyboardInterrupt):  # Ctrl-C skips this agent, not the rest of the sign-in
        return False


def claude_state() -> str:
    got = _read("claude", "mcp", "get", NAME)
    if got is None or got.returncode != 0:
        return ABSENT
    if mcp_url() not in got.stdout.split():
        return OTHER
    return SIGNED_OUT if "Needs authentication" in got.stdout else CONNECTED


def codex_state() -> str:
    got = _read("codex", "mcp", "list", "--json")
    try:
        servers = json.loads(got.stdout) if got else []
        server = next((s for s in servers if s["name"] == NAME), None)
        if server is None:
            return ABSENT
        if server["transport"].get("url") != mcp_url():
            return OTHER
        return SIGNED_OUT if server.get("auth_status") == "not_logged_in" else CONNECTED
    except (ValueError, KeyError, TypeError, AttributeError):
        return ABSENT


def connect_claude(state: str, no_browser: bool) -> bool:
    # --scope user: without it, Claude Code adds the server to the current folder only.
    if state == ABSENT and not _run("claude", "mcp", "add", "--transport", "http", "--scope", "user", NAME, mcp_url()):
        return False
    return _run("claude", "mcp", "login", NAME, *(["--no-browser"] if no_browser else []))


def connect_codex(state: str, no_browser: bool) -> bool:
    if state == ABSENT:
        # `add` starts the sign-in itself, and always in a browser.
        return not no_browser and _run("codex", "mcp", "add", NAME, "--url", mcp_url())
    return _run("codex", "mcp", "login", NAME, *(["--no-browser"] if no_browser else []))


# command, name, its state, how to connect it, and what the member can run when that didn't work
AGENTS = (
    ("claude", "Claude Code", claude_state, connect_claude,
     f"claude mcp add --transport http --scope user {NAME} {mcp_url()}, then /mcp in Claude Code"),
    ("codex", "Codex", codex_state, connect_codex,
     f"codex mcp add {NAME} --url {mcp_url()}, then codex mcp login {NAME}"),
)


def _at_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def offered() -> bool:
    """Only to a person at a terminal, on the platform whose MCP server it is."""
    return _at_terminal() and config.api_url() == config.DEFAULT_API_URL


def _yes(question: str) -> bool:
    return input(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes")


def connect_agents(no_browser: bool = False) -> None:
    """Offers to connect each coding agent installed here. Whatever happens, the terminal's own
    sign-in goes on after it."""
    _seen()
    print("Step 1 of 2: connect your coding agent to Stationhouse")
    installed = [agent for agent in AGENTS if shutil.which(agent[0])]
    for _, name, state_of, connect, by_hand in installed:
        state = state_of()
        if state == CONNECTED:
            print(f"  {name} is already connected.")
        elif state == OTHER:
            print(f"  {name} already has another MCP server named {NAME}, so it was left as it is.")
        elif not _yes(f"  Connect {name}? It opens Stationhouse in your browser, where you allow it."):
            print(f"  Skipped {name}.")
        elif connect(state, no_browser):
            print(f"  {name} is connected. Restart it if it's open.")
        else:
            print(f"  {name} isn't connected yet. To do it yourself: {by_hand}")
    print(f"  {'Any other agent' if installed else 'Your agent'}: add the MCP server {mcp_url()}\n")
    print("Step 2 of 2: sign in this terminal")


def _seen() -> bool:
    """Remembers that the member was told; False when it couldn't."""
    try:
        save_settings({**load_settings(), "mcp_offered": True})
        return True
    except OSError:
        return False


def tip() -> None:
    """Once, for a member who signed in before `login` had step 1."""
    if offered() and not load_settings().get("mcp_offered") and _seen():
        print("\nYour coding agent can now use Stationhouse directly. Connect it: stationhouse login", file=sys.stderr)
