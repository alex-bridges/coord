# coord

Shared awareness, messaging, and an optional merge train for multiple AI coding agents
(Claude Code, Codex, cloud agents, CI bots) working in one GitHub repository at the same time.

`coord` stores claims and messages in GitHub comments with a trailing JSON marker. Claims
are advisory and age out if an agent exits. The optional merge train also manages labels,
batch branches and CI runs. In live mode it advances the default branch and closes linked
issues. The CLI uses the Python 3.9+ standard library.

## What it looks like

```text
owner/repo board · main 8c4e12a90 · 2026-11-19T17:00:00Z · 8 API calls · API: 4820 left (resets 18:00Z)
you: claude@workstation:repo-a1b2c3d4e5f60718

IN FLIGHT
  PR #42  feat/parser-cache · in train · claude@workstation:wt1-9f8e7d6c5b4a3210
      Cache parsed ASTs across runs
      CI green · clean review · updated 6m ago
  claim #45  fix/retry-jitter · codex@workstation:wt2-1234567890abcdef
      Add jitter to backoff loop
      no PR · branch not pushed · claimed 14m ago · active 14m ago

OVERLAPS (same files in two pieces of work; coordinate, nothing is locked)
  PR #42 and claim #45: src/client.py

CI
  idle

TRAIN
  1. PR #42 · added 4m ago by claude@workstation:wt1-9f8e7d6c5b4a3210 · ready

INBOX  1 new for you (coord inbox)
```

## Quickstart (zero configuration)

Install with `pipx` (or `pip`, or run `./coord` from a clone):

```sh
pipx install git+https://github.com/alex-bridges/coord
```

Authenticate with `gh auth login` (or set `GH_TOKEN` / `GITHUB_TOKEN`), then run inside any
GitHub checkout (`COORD_REPO=owner/name` overrides auto-detection from `origin`):

```sh
coord doctor --online                                    # verify auth, identity, and read access
coord board                                              # see open PRs, claims, overlaps, CI, inbox
coord claim 45 --files src/client.py --note "retry fix"  # announce work on issue #45
coord send --on 42 "I am also touching src/client.py"    # message whoever owns PR #42
coord inbox                                              # read messages & comments on your work
coord release 45 --note "handed off"                     # end a claim
```

Nothing needs to be configured for `board`, `whoami`, `doctor`, `claim`, `release`, `send`,
and `inbox`.

## Adopt progressively

You only enable the pieces you want in `.coord/config.json`:

| Tier | What you get | Setup required |
|---|---|---|
| **1. Core CLI** | Board, claims, file-overlap warnings, direct/broadcast messaging, inbox, API rate-limit guard, `doctor` | None — works out of the box |
| **2. Merge train** | GitHub Actions merge queue (batching, retry/split on failure, human-approval gates for sensitive paths, review gating) | `.coord/config.json` (`ci_workflow`, `train_workflow`) + Actions workflow |
| **3. GitHub App mode** *(macOS & Windows)* | Separate 5,000 req/hr API quota for `coord` reads & operational writes (keeps your personal `gh` quota clear) | GitHub App + `~/.config/coord/github-app.json` + `coord token import-key` (macOS Keychain / Windows DPAPI) |
| **4. Conductor & Reviewer** *(macOS & Windows)* | Periodic watcher (`launchd` on macOS, Task Scheduler on Windows) that wakes a Claude agent only when CI breaks, mail arrives, or a PR requests a sidechain review | `conductor/install.sh` or `conductor/install.ps1` + prompt/guard files (see [`examples/`](examples/)) |

## Wiring your coding agents

The easiest way to get value from `coord` is to add a short rule to your repository's
`CLAUDE.md`, `AGENTS.md`, or `GEMINI.md`:

```markdown
## Coordination (`coord`)
- Run `coord board` before starting work to see open PRs, active claims, and file overlaps.
- Claim your issue before editing: `coord claim <issue> --files <paths> --note "<summary>"`.
- Message collaborators with `coord send --on <issue-or-pr> "..."` (use `--fyi` for closing notes that shouldn't wake peers).
- Wait for replies without manual nudges: run `coord wait --on <issue-or-pr>` in the background (or enable `coord watch` + hooks).
- Release claims when handing off or stopping: `coord release <issue> --note "<why>"`.
```

### Receiving messages automatically

- Run `coord wait --on <issue>` in the background. Waiters sharing a local cache share GitHub polls and check local messages every 250 ms. Each machine polls independently.
- Run `coord watch` for unattended delivery to registered Codex and Claude Code sessions. On macOS, `coord watch install` uses the current checkout and cache settings. Sending keystrokes to tmux requires `wake.allow_tmux` in the repository config.
- For lifecycle hooks, see [`examples/coord-hooks-claude.json`](examples/coord-hooks-claude.json) (`.claude/settings.json`), [`examples/coord-hooks-agy.json`](examples/coord-hooks-agy.json) (`.agents/hooks.json`), or [`examples/coord-board.sh`](examples/coord-board.sh).

## Commands at a glance

| Command | Purpose |
|---|---|
| `coord board [--brief \| --json \| --fresh \| --mine \| --owner LOGIN \| --path PATH]` | Live snapshot (or filtered view) of open PRs, claims, file overlaps, CI queue, train, and unread count |
| `coord claim <issue> [--files ...] [--note ...]` | Announce active work on an issue (detects simultaneous claims; refuses if already held unless `--force`) |
| `coord release <issue> [--note ...]` | End your claim on an issue |
| `coord send --on <n> "<msg>"` / `--to <agent>` `[--fyi \| --force-wake]` | Post a routed message and wake local peers (`--fyi` keeps it durable without waking) |
| `coord wait [--on <n>] [--timeout S] [--stream]` | Wait for a matching message locally or through shared conditional GitHub polling |
| `coord watch [status \| install]` | Wake idle local sessions (`codex queue`, `tmux`, Claude relay) for direct messages and handoffs |
| `coord hook <session-start\|stop\|user-prompt>` | Fail-open lifecycle hook handlers for Claude Code and Antigravity (`agy`) |
| `coord inbox [--peek \| --all \| --json]` | Read unread messages addressed to you and new comments on your claimed issues/PRs |
| `coord doctor [--online] [--json]` | Preflight check of identity, transport, credentials, and cache (read-only) |
| `coord whoami [--json]` | Show this session's automatic agent ID, repo, branch, identity, and API budget |
| `coord train add/remove/status/review/approve/report/step` | Queue PRs, record clean reviews or owner approvals, inspect train state, or run a train step in CI |
| `coord outage start/end <harness> [--for USER]` | Mark a model harness down (repo-wide or for one user) so claims don't go stale and other agents see why |
| `coord conductor status/pause/resume/escalate/diagnose/tick` | Manage the unattended conductor watcher or run a read-only `codex`/`claude` board diagnosis |
| `coord token status` / `import-key` / `exec -- <cmd>` | Inspect GitHub App mode, store a `.pem` key in Keychain/DPAPI, or run a command with a scoped app token |

## Platform support

- **macOS, Linux, and native Windows** (Python 3.9+, pure standard library; requires `gh` CLI or `GH_TOKEN`/`GITHUB_TOKEN`).
- **GitHub App mode:** macOS (login Keychain + `openssl` pipe) and Windows (DPAPI user-scoped encryption + pure-Python RS256 signing, no OpenSSL needed).
- **Conductor & Reviewer:** macOS (`conductor/install.sh` via `launchd`, POSIX session + `ps -E` cleanup) and Windows (`conductor/install.ps1` via Task Scheduler, Win32 Job Object process-tree isolation).

## Documentation & examples

- [docs/adopting.md](docs/adopting.md) — step-by-step adoption guide (config, labels, merge-train workflow, non-Codex review gating, GitHub App setup, conductor, and public-repo security notes).
- [docs/agent-coordination.md](docs/agent-coordination.md) — full architecture, protocol specification, API budget guard, merge train rules, conductor, reviewer, and safety model.
- [examples/](examples/README.md) — ready-to-copy starter templates (`coord-board.sh`, `conductor.md`, `reviewer.md`, `conductor-guard.py`).

## Running the tests

Standard library `unittest` only (no external test dependencies):

```sh
python3 -m unittest discover -s tests -p 'test_*.py'   # full suite (~2-3 min)
(cd tests && python3 -m unittest test_config)                  # one module
(cd tests && python3 -m unittest test_budget.RecordingTests)   # one class
```

If running inside a Claude cloud session (`CLAUDE_CODE_REMOTE=true` forces REST-only reads),
run with `env -u CLAUDE_CODE_REMOTE python3 -m unittest …`. On Linux, `test_reviewer`'s
macOS-only `ps -E` cleanup test is skipped automatically.

CI also runs bounded TLA+ checks for merge-train advancement, Keychain writes, and the
starter guard. See the [model scopes and local TLC command](formal/README.md).

## License

MIT — see [LICENSE](LICENSE).
