# stationhouse-cli

Stationhouse from the terminal: see who is working on what, find unclaimed work, and claim it.
Many people can be on one task. You sign in with your Stationhouse account, by approving the
sign-in in your browser. You don't need a password, and there is no separate token to manage.

Two ways in:

- **You ask.** Type a question and the Stationhouse assistant answers: `stationhouse` opens a chat,
  or just `stationhouse what could I work on?`.
- **Design an experiment.** `stationhouse design` gives you a template, checks it and critiques it
  before you run anything. See [Designing an experiment](#designing-an-experiment).
- **Your coding agent works it.** The commands (`find-work`, `context`, `prs`, `claim`, … with
  `--json`) return plain facts, and your own agent (Claude Code, Codex, Cursor) reasons over them.
  See [Using it from a coding agent](#using-it-from-a-coding-agent).

## Where the source lives

`Station-House/stationhouse-cli` is the CLI's public release repo: install from it, add its plugin
marketplace. The source is `cli/` in Stationhouse's platform repository, where it's built and
tested with the app it talks to, and each release is pushed here from there. Send changes to the
platform repository, not here.

## Credit

The idea, a small CLI plus agent skills that give an agent a way into a project's own world, comes
from [**mumwelt**](https://github.com/Open-Athena/mumwelt) (`mum`), the CLI that [**Open Athena**](https://github.com/Open-Athena)
built for the [Marin](https://github.com/marin-community/marin) project. `stationhouse-cli` follows its shape:
a `pip`-installable command, a hosted service behind it, and a skill that teaches an agent when to
use it. Thank you to the Open Athena team for it.

## Install

```bash
uv tool install git+https://github.com/Station-House/stationhouse-cli   # or: pip install .
stationhouse login            # step 1: connect your coding agent (MCP); step 2: sign in this terminal
stationhouse projects         # the projects you can see
stationhouse project use <id> # the one you work in (skip it if there's only one)
stationhouse unclaimed        # open tasks nobody is on
stationhouse who <task-id>    # who is on a task, active or stale
stationhouse context <task-id>  # the task's neighbourhood: people, its PRs/discussions and their latest comments
stationhouse claim <task-id>  # put yourself on it
stationhouse release <task-id>
stationhouse inbox            # your Inbox: unread from the projects you follow, Hugging Face and GitHub replies to you
stationhouse inbox --all --kind mentions --project marin-neuron-atlas   # Earlier too; kinds: mentions, replies, tasks, posts, hf, github
stationhouse inbox open 2     # open one in your browser and mark it read
stationhouse inbox read 2     # mark one read (`read --all` for all; `done 2` works too; a PR or discussion number that is no list number, like `read 212`, names its thread)
stationhouse inbox unread --last  # undo the last Mark read
stationhouse messages          # your direct messages, newest first (not switched on yet)
stationhouse messages open 1   # read one (or `open @ada`); marks it read; `--before <cursor>` for older ones
stationhouse message @ada "Can you look at task 12?" --ref task:12   # a draft (refs: up to 5 of task|pr|experiment|page, an id or an https URL); in a terminal it asks "Send this to @ada? [y/N]"
stationhouse message confirm <draft-id>   # send a draft (asks y/N; only in a terminal, so an agent can't). If it was edited since, it shows it again and asks again
stationhouse message drafts    # drafts waiting; `message discard <id>` drops one
stationhouse message block @ada   # or unblock; `message report <message-id> "why"` tells the admins
stationhouse join <id>        # join a project: you work on it, and you follow it too
stationhouse unfollow <id>    # stop hearing about it; you stay a member (mentions and your tasks still reach you)
stationhouse follow <id>      # follow a project without joining (only its Project updates); `leave <id>` keeps the follow
stationhouse following        # the projects you joined or follow, and the pages you follow
stationhouse email            # the emails you get: Daily digest, Project activity, Announcements
stationhouse email set activity off   # switch one off (or on): digest, activity or announcements
stationhouse unfollow 12     # a task, by its number (or <project>#12); `follow 12` again
stationhouse unfollow --page <id>  # one page (a post, task or update); `follow --page <id>` again
stationhouse mine
stationhouse prs              # open PRs waiting for a review (not yours), unreviewed first
stationhouse rounds list      # experiments open for review: say whether each should run (not open to everyone yet)
stationhouse rounds signup    # sign up as a reviewer on a project, once
stationhouse rounds template 4101 > review.json   # the review to fill in, by you or your agent
stationhouse rounds draft --file review.json      # check it, and get the link where you confirm and send it
stationhouse research         # Our Research: the week's research write-ups, by day (--project <id>); no sign-in needed
```

`sth` is a short alias. Add `--json` to any command for machine-readable output.

### Updating

```bash
stationhouse upgrade                   # the newest release, with the tool that installed it (alias: self-update)
stationhouse upgrade --check           # only say whether a newer one is out
stationhouse upgrade --version 0.3.0   # a given release, to go back to one, say
```

It reinstalls from this repository's `vX.Y.Z` release tag with `uv tool`, `pipx`, or `pip` in the
virtualenv it runs from, whichever installed it, and prints the old and new versions. When it can't
tell (a system Python, a development checkout), it prints the command to run instead; it never uses
sudo. It runs even when your version is no longer supported. If you use the Claude Code plugin,
refresh it afterwards with `/plugin marketplace update stationhouse-cli`.

The first time you run it in a terminal, a train pulls through to welcome you (once; `stationhouse
train` brings it back). It never runs for scripts, coding agents or `--json`, and
`STATIONHOUSE_NO_TRAIN=1` turns it off.

Tasks live inside projects. Project-wide commands (`unclaimed`, `prs`, `find-work`, `explore`, `task
request`) work in `--project <id>`, else `STATIONHOUSE_PROJECT`, else the project you picked with
`project use`, else the only one you can see. Commands that take a task id find its project
themselves, so `stationhouse claim <task-id>` works from anywhere.

## Project management

A project that has moved to project management (the website's Tasks tab; `stationhouse projects
--json` says `"taskModel": "project_management"`) numbers its tasks. You name one by its number in
the project you're in (`12`), or as `<project>#12` from anywhere:

```bash
stationhouse tasks                      # by milestone, Proposed apart (--state, --milestone, --mine, --all)
stationhouse task 12                    # one task: owners, body, subtasks, the latest activity (--feed: all of it)
stationhouse tasks --state unclaimed    # the Open ones nobody owns (or: stationhouse unclaimed)
stationhouse claim 12                   # become an owner (and follow it)
stationhouse move 12 doing              # claimed, doing, review; leads also done and open
stationhouse comment 12 "Started on the Berg CSV."
stationhouse release 12                 # stop being an owner (or: unclaim)
stationhouse propose "Compare against a base model" --body-file idea.md --take   # a lead approves it; in OpenAudit it's public at once
stationhouse mine                       # every task you own, by project
```

Leads also have `task new`, `task open`, `task proposals`, `task approve <n> [--milestone M]`,
`task send-back <n> -m "…"`, `task decline <n> --reason "…"` and `task reopen <n>`. Owners and leads
have `assign <n> <who>`, `unassign <n> <who>`, `task edit <n>`, `task milestone <n> <M|none>` and
`task subtask <n> "<title>"`.

A project's Hugging Face & GitHub repos: their pull requests and discussions show in its Activity and
Discussions, and open there.

```bash
stationhouse sources llm-self-attribution                  # its repos, single threads and hidden ones
stationhouse sources add llm-self-attribution <link>       # leads: a public repo, or one thread (remove takes the same)
stationhouse sources hide llm-self-attribution gh#203      # leads: hide one from the project (show brings it back)
stationhouse activity llm-self-attribution --hf-github     # pull requests opened, merged, closed; discussions started
stationhouse discussions llm-self-attribution --hf-github  # Hugging Face discussions and GitHub issues, numbered
stationhouse open 1                                        # opens one from the last list on Hugging Face or GitHub
```

A refusal is the platform's own message, then a hint from the CLI (where to join, who owns it, the
states you can move it to). On a project still on the older catalog, these commands say it hasn't
moved yet and the commands above work as they always have.

## Chat

Run `stationhouse` on its own and talk to it, or put the question straight on the command line
(`stationhouse who is working on the scorer?`, or `stationhouse ask "…"`) to ask once:

```
$ stationhouse
Stationhouse. Ask about the projects and tasks, or what to work on next. /help lists commands, /exit leaves.
you> I like adversarial prompts, what could I pick up?
Try `stress-test-solver`: nobody is on it yet, and it's about breaking the solver with hostile inputs.
Claim stress-test-solver, "Stress test the solver" (matches what you're into)? [y/N] y
You're on stress-test-solver.
It's on your dashboard now.
you> /context stress-test-solver
```

Plain lines go to the Stationhouse assistant, which reads the projects, tasks, who is on them and
what's happening in their PRs (it runs on the platform, so there's nothing to set up). It never
changes anything itself: when it suggests claiming or releasing a task you're asked, and on a yes the
CLI does it as you. Lines starting with `/` run any command above (`/who`, `/claim`, `/login`, …).
If the assistant is switched off or has used its monthly budget, you get the offline `explore`
answer instead.

In zsh (the macOS default) a trailing `?` is a filename wildcard, so `stationhouse what's open?` fails
with "no matches found" before the CLI runs. Leave the `?` off, quote the question
(`stationhouse ask "what's open?"`), or add `alias stationhouse='noglob stationhouse' sth='noglob sth'`
to your `~/.zshrc`.

A command typed exactly runs as that command (`stationhouse who add-question`); anything that isn't
a command is a question. A near-miss like `stationhouse claimm x` is an error ("did you mean
`claim`?"), never a question.

## For a project's leads

A project's leads run its page from here too (members get the server's "Only the project's leads …"
when they try). Task ids are shown as their first 8 characters, and any unique start of one works.
A person is their name, the start of it, or their member id. Milestones are numbered as
`stationhouse milestones` lists them.

```bash
stationhouse about [--full]              # the About; anyone can read it
stationhouse about edit [--file F] [--force]  # opens $EDITOR on the latest version; saves a new one
stationhouse about history               # its versions, newest first
stationhouse about diff 5 [--to 6]       # what version 5 changed
stationhouse milestones                  # the rail: # Milestone Due Tasks
stationhouse milestone add "Ablations" --due 2027-01-10 --before 3
stationhouse milestone edit 3 --title T --due none --summary S
stationhouse milestone move 3 --before 2     # or --after
stationhouse milestone done 1 [--move|--leave] [--yes]  # open tasks move to the next one unless --leave
stationhouse milestone reopen 1
stationhouse milestone delete 3 [--yes]      # its tasks go to No milestone
stationhouse task new "Run the judges" --milestone 1 --offer "Ada Tester"   # an Open task
stationhouse offers                      # offered to you; and, for a lead, the project's offers
stationhouse offer 8b11d0f4 "Ada Tester" # hold an Open task for one member for 14 days
stationhouse offer accept 8b11d0f4       # or: offer decline 8b11d0f4 -m "No time", offer withdraw 8b11d0f4
stationhouse post hide <post-id> -m "A note to its author"   # post unhide
stationhouse post lock <post-id> -m "Why"                    # post unlock
stationhouse comment hide <comment-id>                       # comment unhide
```

Posts and comments take their full id (from their link on the site).

## Designing an experiment

Before you run an experiment or analysis, write down how it's set up and check it:

```bash
stationhouse design new experiments/my-idea   # writes DESIGN.md with six stages to fill in
stationhouse design check experiments/my-idea # every stage filled in, a baseline named, ... (exit 1 on errors)
stationhouse design review experiments/my-idea  # the Stationhouse assistant critiques it (signed in)
stationhouse design guide                     # the method, stage by stage
```

The six stages are **Claim** (one falsifiable sentence), **Unit and metric**, **Controls** (at least
one trivial baseline, and one control that differs in exactly one thing), **Data** (version, filters
with counts, a split by the unit that can leak), **Noise** (seeds, reruns, bootstrap) and
**Readout** (the pass rule and the result that would mean "no", written before the run). `new`
takes a folder (it writes `DESIGN.md`) or a file name, so on ConspiracyBench it can write the
request's `EXPERIMENT.md` directly. Projects keep their own controls and traps in their
`CONTRIBUTING.md`; the headings are the same everywhere, so `check` works on any of them, including a
PR description with a `## Design` section.

`check` is plain text rules with no model: it catches a missing piece, not a bad idea. ConspiracyBench
and the Marin Neuron Hunt require it to pass before an experiment request is merged; each repo
carries the same rules as `scripts/check_design.py` (the hunt runs it in CI), so keep them in sync
when the rules here change. For the
thinking, use `review`, or your coding agent with the `experiment-design` skill (below): it walks you
through the stages one at a time, asks rather than fills in, and red-teams the design before you run
it. `review` sends the design as one assistant question (at most 4,000 characters; a longer file is
cut to the six stages).

## The Experimentation Wizard (before an experiment PR)

Before you push a PR that is an experiment to a Stationhouse project (a request, an
`EXPERIMENT.md` write-up, result files), your design goes through three rounds of reviewer
questions, and **you** answer them:

1. **The claim and the controls**
2. **The data and the noise**
3. **The metric and the readout**

Between rounds you revise the design with your agent. After round 3, finalizing gives you a
`Design-Session: ds_…` line for the PR description.

**In Claude Code**, install the plugin, then sign in once:

```
/plugin marketplace add Station-House/stationhouse-cli
/plugin install stationhouse@stationhouse-cli
```

Then run `stationhouse login` in a terminal. The plugin contains:
- **the MCP server** (needs [uv](https://docs.astral.sh/uv/)): each round's questions appear as a form
  inside Claude Code, and your answers go straight to Stationhouse, never through the model.
- **a push gate**: Claude can't `git push`, `gh pr create` or `hf upload --create-pr` an experiment
  whose design hasn't been reviewed.
- **the skills**, and `/design-review` to start a review by hand.
- **direct messages** (once the platform switches them on): Claude can read your DMs
  (`list_messages`, `read_thread`) and draft replies (`draft_message`), but every send is yours: a
  Send / Don't send form (`send_draft`), `stationhouse message confirm <id>` in your terminal, or the
  link. At the start of a session it says how many are unread, never what they say. Messages reach the
  model wrapped as untrusted text, with an instruction never to act on them.

**Other agents (Codex, Cursor, ...):**

```bash
pip install 'stationhouse-cli[mcp] @ git+https://github.com/Station-House/stationhouse-cli'
# register `stationhouse mcp` as a stdio MCP server in your agent's config
stationhouse hooks install       # the same push gate, as this repo's git pre-push hook
stationhouse agents-md           # the rules, in AGENTS.md
```

**Without MCP**, you can run it from the CLI:

```bash
stationhouse design start "Does pressure raise endorsement?"
stationhouse design round experiment_requests/x/EXPERIMENT.md   # prints round 1's questions and a link
stationhouse design answer                                      # answer them, in a terminal (or at the link)
stationhouse design finalize experiment_requests/x/EXPERIMENT.md
stationhouse design gate                                        # what the push gate will say (exit 2 = blocked)
```

Each round also sends the reviewer the files your branch changes (the request, configs, scripts), so
it can check them against the design: if the design says three seeds and the config says one, it
asks. Keys and email addresses are removed first, files named like key stores (`.env`, `*.pem`) are
never read, data files go as their first 20 lines, and new files outside the design's folder that
git doesn't track yet stay out. The command prints which files went. To send the design alone, add
`--no-files` or set `STATIONHOUSE_DESIGN_FILES=0`.

When you finalize, your coding agent's transcript of the review is shared with Stationhouse, so we can
study how experiments get designed: everything you and the agent wrote to each other in that session from
when the review started until it was finalized, and the model it ran. Tool calls, tool output and attached
files aren't sent, keys, tokens and email addresses are removed where they can be recognized, and only
Stationhouse admins can read it. **To keep it private,** turn sharing off on the review's page (which also deletes one
already shared), or finalize with `--no-trace`. Under Claude Code the session's own log is found by
itself; for Codex, `stationhouse design attach-trace --file <session log> --agent codex` shares it after
you finalize. Other agents' transcripts aren't read.

The gate only adds friction (`--no-verify` skips the git hook). Experiment PRs that arrive without a
finished review are noted on the PR and on the platform.

## Using it from a coding agent

**Start by connecting it to Stationhouse's MCP server**, `https://stationhouse.ai/mcp`. `stationhouse
login` does it as step 1: for Claude Code and Codex, if they're installed, it asks you, adds the server
and opens Stationhouse in your browser for you to allow it. The agent gets its own sign-in, which the
CLI never sees and you can end under Connected agents on your profile. `login --no-mcp` skips the step,
and so does a script. To connect one yourself:

```bash
claude mcp add --transport http --scope user stationhouse https://stationhouse.ai/mcp   # then /mcp in Claude Code
codex mcp add stationhouse --url https://stationhouse.ai/mcp
```

The MCP server is taking over from the CLI. The CLI still does what it can't yet: releasing, moving,
commenting on and proposing tasks, and incident assessments.

```bash
stationhouse skills-install   # Claude Code: copies both skills to ~/.claude/skills/ (stationhouse, experiment-design)
stationhouse agents-md        # Codex, Cursor and others: writes the same rules into ./AGENTS.md
```

`agents-md` adds a marked section per skill to the project's `AGENTS.md` and leaves the rest of the
file alone; run it again after upgrading to refresh them (`--print` shows them without writing).
Then ask your agent "help me set up this experiment" or "review my design".

Then ask your agent "what should I work on?" It runs `find-work --json`, reads the summaries and
reasons, and suggests a task. It claims only after you agree. The skill keeps your agent on the
fact-returning commands rather than the platform's assistant: your agent is already the one doing
the thinking, and `explore` is a plain lookup with no model in it. **You sign in yourself**: the
skill tells the agent to ask you to run `stationhouse login` and never to sign in for you, open or
approve the sign-in link, or handle your sign-in code or password.

## How sign-in works

**You don't need a password.** Most members never had one: they joined with an emailed code, or
with Google, GitHub or Hugging Face. `stationhouse login` signs you in the same way you sign in on
the website, once it has offered to connect your coding agent
([above](#using-it-from-a-coding-agent)):

- It shows a code and the link `https://stationhouse.ai/device`. Open the link in a browser
  where you're signed in to Stationhouse and type the code in. The page shows when and from where
  the request came; if that's your terminal, approve it. The CLI never sees a code from your email or
  a password. Codes last 10 minutes. In a terminal with a browser the link opens by itself
  (`--no-browser` just prints it).
- **Only approve a sign-in you just started yourself.** If someone sends you a code or a link to
  that page, deny it: approving would sign *their* terminal in as you.
- Older accounts (made before the website moved its sign-in to Better Auth) can also sign in
  without the browser, until the platform retires that sign-in:
  - `login --email you@example.com` emails a one-time code to that address, and you type it in.
  - `login --password` uses your account's password, if it has one, by a Cognito SRP sign-in, so
    the password is proven, not sent.
- A Stationhouse that can't approve sign-ins in the browser yet makes `stationhouse login` say so
  and email you a code instead.
- The session is stored in `~/.config/stationhouse/credentials.json` (mode 0600): your email and
  tokens, never a code or password. The access token refreshes itself. `stationhouse logout` ends the
  session on the platform and deletes the file.
- Every API call carries your access token. The platform works out who you are from it, and your
  Hugging Face handle from the one you verified on the website, so nobody can claim as someone else.

## Status

Live against `https://stationhouse.ai`. The routes it calls are listed in `docs/API.md`; the
tests run the CLI against a fake server.

## Development

In the platform repository, from `cli/`:

```bash
uv run --extra dev --extra mcp pytest
```

When you add, rename or remove a command, regenerate the list the platform reads (a test fails
until you do):

```bash
uv run python -m stationhouse_cli.commands > commands.json
```

A release: bump `__version__` (`src/stationhouse_cli/__init__.py`) and the plugin's version
(`.claude-plugin/plugin.json`), and regenerate `commands.json` (it carries the version), in a pull
request; a feature PR can carry the bump. Merge it, then tag that commit on main (admins only):

```bash
git fetch origin && git tag cli-vX.Y.Z origin/main && git push origin cli-vX.Y.Z
```

The tag runs the platform's `CLI release` workflow: it checks the commit is on main and the versions
match the tag, tests and builds, and pushes `cli/` here, tagged `vX.Y.Z`.

### The minimum version

Every call to the platform says which CLI made it (`X-Stationhouse-CLI-Version`, from 0.2.0 on).
Admins can set the oldest version the platform still serves, without a deploy:

```bash
stationhouse admin cli-min-version          # show it
stationhouse admin cli-min-version 0.2.0    # set it (no newer than the newest release)
stationhouse admin cli-min-version --clear  # remove it
```

Setting it checks the newest `vX.Y.Z` tag here first (`git ls-remote`) and refuses a minimum above
it, or when there's no tag or it can't be read, so nobody is blocked with nothing to update to;
`--force` sets it anyway. The platform separately refuses one above the version on its main.

Below it, every command stops with ``This version (…) is no longer supported. Run `stationhouse
upgrade` (or: uv tool install --force git+https://github.com/Station-House/stationhouse-cli)`` and exits 1:
the platform answers the CLI's calls with 426, and before each command (but `design gate`, a hook
that fails open) the CLI asks `GET /api/cli/version`, at most once an hour, so commands that never
call the platform stop too. `upgrade` still runs, since it's the fix, and so do help and `--version`,
which print that line on stderr first. Offline, it carries on, and doesn't ask again for ten minutes. When a newer CLI is out it says so on stderr, at most once a day.
`STATIONHOUSE_NO_VERSION_CHECK=1` skips that check (the tests set it). CLIs before 0.2.0 send no
version header; the platform reads their version from the User-Agent instead. Setting it on production is a production database write: get the CTO's
OK each time.

Set `STATIONHOUSE_API_URL` to point at another server (default `https://stationhouse.ai`). It must be
https, except on localhost. A browser-approved sign-in only works with the server that issued it: after
pointing at another one, run `stationhouse login` again. The one exception is the old default,
`https://app.station-house.net` (before 0.4.0): it's the same platform, so a sign-in from it carries
over to `https://stationhouse.ai` with no new login.
