# Nightly

Nightly runs one eligible Errand whenever no development ticket can start.
It checks development work again after each Errand.
The shared `Heim/agents/kinds.yaml` selects job-opening, summarize, research and
freestyle Blocks. A description can override them under `## Agent brief`.
The model has read-only web tools. The runtime claims the issue and posts one
result through Heim MCP. It returns the issue to Todo with `agent:done`.
Set `ALLOWED_ACTOR_IDS` in nightly.env to the comma-separated Linear user IDs
whose replies can clarify an Errand. An empty list ignores all replies.
After two retries within budget, questions alone release the claim and appear
as an error in the Night report. A human must clear existing `needs-info` holds.
For web access set
`OLLAMA_API_KEY` in the service environment. See
[the Kind guide](../../linear/kinds-yaml-guide.md).


Nightly is Alex's overnight developer. Every night at 00:01 an Apple Shortcut starts
it in one Rex session. It asks Linear for the best ready Ticket, works it in a fresh
work copy with Claude Code headless on Ollama, runs the repo's Gates, opens a PR, and
then - when the Registry allows it - rebases, waits for CI, squash-merges, deploys,
runs the prod Smoke test and moves the Ticket to Done. Then it takes the next Ticket.
A repo without a Smoke test stops at a green PR.

<img width="2048" height="2048" alt="Gemini_Generated_Image_acsxe9acsxe9acsx" src="https://github.com/user-attachments/assets/a8d24031-8a40-4b1e-8d7b-6e79999cdb01" />

It is Familiar's sibling. Familiar reacts to a delegated Ticket and stops at a draft PR.
Nightly picks its own Tickets on a schedule.

## M3 flow

```
Shortcut (00:01) -> bin/start.sh -> rex new nightly-MMDD --keep-open -> nightly.py
  window:    start/end from nightly.toml; no new Attempt with < 45 min left
  quota:     8 weekly percentage points per Night, 70% weekly ceiling
             meter before and during model calls, shared across restarts
  pick:      ask Linear before every Attempt (no local queue)
             team LAG, agent:dev, Backlog/Todo, no ready-for-human,
             not delegated, no open blockers, no open children
             Paused Tickets first (found by the <!-- nightly:paused --> comment),
             then active siblings, then features with fewest remaining units,
             then standalone work. Ties use Tier (Maintenance, open Making,
             closed Making, other),
             then Linear priority (none last), then oldest
  route:     repo:<name> label first, then Linear project -> Heim/agents/repos.toml
             unroutable Ticket: one comment naming the missing repo: label
  work:      fresh worktree from origin/main on nightly/<id>-<slug>
             Paused Ticket: a fresh worktree from its pushed branch + Handoff
  plan:      one read-only engine call before any code (--max-turns 30, 10 min,
             --disallowedTools Bash,Edit,Write,NotebookEdit), JSON units
             with title, delivers, files, est_lines, depends_on (from 1), test_target
             Heim/agents/planlib.py validates it (shared with Familiar):
             at most 5 units, no cycle, each <= unit_margin_pct (60%) of the PR
             limit, independent units share no file, every unit names a test
             target, depends_on counts from 1; one retry, then Stopped
             one unit runs as today; several: the plan is recorded on the parent
             first (nightly:plan-units), then Sub-tickets are created from it, each
             with a nightly:unit line and blocking edges; every Queue pass repairs
             missing units and edges (ADR 0014)
             independent units run the same Night from origin/main, dependent
             units wait for the blocker to merge
  engine:    ollama launch claude ... --settings <deny list> --max-turns 150
             --append-system-prompt <shared rules + Stack guide> -p <prompt>
  pause:     quota out or 06:00 mid-Attempt -> push the branch, post the Pause marker,
             wait for the balance reset (or retry every 10 min), resume it first
  split:     PR-size Gate refuses or the model says NIGHTLY_SPLIT:
             same unit JSON and planlib validation as the plan, 2-5 units,
             recorded and created the same way, worked the same Night
             a Sub-ticket is never planned or split again (depth stays 1)
  parent:    closes only when every planned Sub-ticket is Done (a green PR is
             not enough)
  cap:       10 regular PRs per repo, 20 total, 3 separate drafts per repo
             refresh at selection and publication, defer overlapping files
             retain pushed branches when draft capacity is full
  gates:     commits exist, no uncommitted tracked changes, protected paths,
             PR <= max_changed_lines, each commit <= 200 counted lines,
             a test change unless docs only, repo checks (2 fix rounds)
  ship:      push the branch, gh pr create "Fixes LAG-n: ...", wait for green CI
             rebase on main, rerun checks and CI, then squash-merge the PR
             deploy, Smoke test with retries, optional acceptance command
             merged -> Ticket Done with a Shipped comment linking the PR
             no Smoke test or auto_merge off -> green PR, comment, no merge
  rollback:  a failed Smoke test after merge: revert PR at once, redeploy, Smoke
             again, report both results; that repo is skipped for the Night
             a second rollback in the same Night ends the Night (exit 1)
  stopped:   draft PR if capacity permits, ready-for-human, Todo and a comment with the reason
  brake:     3 Stopped Attempts in a row (or a Night or weekly budget stop) end the Night
  report:    one project update on the Linear project Nightly: Awaiting review, Shipped, Stopped,
             Paused, Split and Skipped with links, Runs, quota waits, weekly usage
  repeat:    next Ticket until the queue is empty, the Night ends, or < 45 min left
```

`--dry-run` does everything except push and Linear writes, and prints the Night report.
`--pick-only` prints the ranked queue (Paused Tickets first) with every skip reason.
`--issue LAG-n` limits selection to one eligible Ticket or Errand.

## Night budget and review capacity

[ADR 0015](docs/adr/0015-night-budget-and-feature-completion.md) records the
selection order, fallback switch and recovery rules. The balance is shared.
Nightly reserves 0.1 percentage point for reporting latency and checks the
ledger every five seconds during model calls. It reads `/api/balance` at most
once every `balance_poll_seconds` (60) because the endpoint rate-limits a burst
with HTTP 429; a transient miss after the first reading is retried after
`balance_retry_seconds` (15) for up to `balance_grace_seconds` (60). In-flight
usage can still exceed the target. A missing or regressing balance stops new
work. Inspect the active date's
`budget-YYYY-MM-DD.json` in `~/Library/Application Support/nightly/` before
restarting. Keep that file in place for the whole Night, including dry runs.

## Files

| File | What |
|---|---|
| `nightly.py` | The supervisor, Queue, Registry, Engine, Gates, GitHub, Tracker and Night. Python stdlib only (3.11+) |
| `nightly_policy.py` | Night budget, review capacity and feature order |
| `nightly.toml` | Night settings, model and launch line, Gate limits. No repo list |
| `nightly.env.example` | Copy to `~/.secrets/nightly.env` |
| `bin/start.sh` | Host + lock check, then one Rex session. The Shortcut calls only this |
| `tests/` | A whole Night in-process: fake Linear, fake engine, bare git origin, fake gh, fake quota, fake clock |
| `tests/fixtures/` | The real `/api/balance` response and the documented quota-out text |
| `../planlib.py` | Plan JSON parsing and validation, shared with Familiar (in Heim, next to the Registry) |

Repos and their Gates live in the shared Registry, `Heim/agents/repos.toml`, outside
this repo and outside every work copy. Docs, ADRs and CONTEXT.md live one folder up,
in `Heim/agents/nightly/`.

## First start on the Mac mini

1. Copy and fill in the secrets file:

   ```bash
   cp nightly.env.example ~/.secrets/nightly.env
   chmod 600 ~/.secrets/nightly.env
   ```

   Set `NIGHTLY_HOST` (the `scutil --get LocalHostName` value) and `LINEAR_API_KEY`.

2. `gh auth status` must be logged in as `thegostev`, and `rex` must be on PATH.

3. Check the Registry path and each repo's `path` in `~/Documents/Obsidian/Heim/agents/repos.toml`.

4. `python3.13 nightly.py --pick-only` - the ranked queue and every skip reason.
   Nothing changes, and this is safe to run on any Mac.

5. `python3.13 nightly.py --dry-run` - also makes work copies, runs the engine and the
   Gates, and stops before push. No Linear or GitHub writes.

6. `bin/start.sh --dry-run` - the same inside a Rex session. Watch it with
   `rex capture -s nightly-MMDD --trim`.

## Apple Shortcut

Shortcuts > new shortcut > **Run Shell Script** (shell zsh):

```bash
"$HOME/Documents/Obsidian/Heim/agents/nightly/nightly/bin/start.sh"
```

Then Automation > Time of Day > 00:01 > run that shortcut > **Run Immediately**,
no "Ask before running". The script returns as soon as the Rex session starts; the
Night keeps running inside Rex.

macOS privacy: the Night is a child of the Rex server, so Rex needs access to
`~/Documents` (System Settings > Privacy & Security > Full Disk Access, or Files and
Folders > Documents). If Shortcuts cannot read `start.sh`, copy it to `~/bin/` and call
that copy.

## Daily

| Task | Command |
|---|---|
| See sessions | `rex ls` |
| Watch a Night | `rex capture -s nightly-MMDD --trim` |
| Wait and get the exit code | `rex wait -s nightly-MMDD` |
| Logs | `ls -t ~/Library/Logs/nightly/ \| head`, `tail -f ~/Library/Logs/nightly/nightly-MMDD.log` |
| One Ticket by hand | `bin/start.sh --issue LAG-1217` |
| Clean an old session | `rex kill nightly-MMDD` |
| Stale work copies | `git -C <repo> worktree list`, then `git worktree remove --force <path>` |

Exit codes of the Night (read with `rex wait`): **0** Night done, **1** ended by the
Brake (3 Stopped in a row, a second rollback, or a Night or weekly budget stop), **2** setup
error (host, lock, secrets, Registry, Rex).

## Tests

```bash
python3.13 -m unittest discover -s tests -v
```

The tests run a whole Night in-process with fakes at the edges only. They assert
outcomes: what reached the bare origin, which PRs the fake `gh` saw, what Linear holds,
what the Night report says. No Ollama, Linear or GitHub call is made.
`PlanTest` and `PlanValidateTest` cover the plan call, its validation and the split
into units; the validator under test is the real `Heim/agents/planlib.py`.
`PlanHardeningTest` keeps the review scenarios A-H: the parent stays open on green PRs,
the unit is read back from Linear, a Linear failure halfway is repaired, the fallback
split is validated, a dry run waits at the cap, depends_on 0 is rejected, a non-JSON
plan is retried, and the plan call is short, read-only and leaves nothing behind.
Nightly's own git commands need a git identity; the Mac mini has one.

`tests/fixtures/balance-legacy.json` is a real `/api/balance` response. Pause detection
also reads that endpoint after an engine error, so it does not rely on the error text
alone. `tests/fixtures/quota_out.txt` records the documented 429 shape; the trial Night
still has to capture the real quota-out text from Claude Code.

## Not in Nightly yet

- No parallel Attempts, no model-resolved merge conflicts, no daily run (all out of
  scope in the spec).
- No repo has a Smoke test yet. Until one does, Nightly stops at a green PR there and
  never merges. The deploy and Smoke commands are read from each repo's Registry entry.
- A Stopped Ticket is not retried that Night: it gets `ready-for-human`, moves to Todo
  and is skipped by the next Queue query.

## Model launch inside Rex

The scheduled Rex terminal runs the supervisor so it can enforce the lock,
quota ledger, timeouts and repository gates. For each primary call it runs

```sh
ollama launch claude --model deepseek-v4.1-flash:1214-cloud
```

Nightly appends `--yes --` and Claude Code's unattended flags and prompt.
Both providers use a temporary profile, `--no-session-persistence`, empty
settings sources and strict MCP configuration. Only errands receive the Heim
web server. See the [incident review](docs/post-mortems/2026-12-25-ollama-only.md).

### Meta inference fallback

Ollama remains primary. If its session quota is exhausted (with a verified
remaining Night/weekly allowance), or the engine returns a recognized upstream
rate-limit/availability error, Nightly can invoke the existing Mac launcher
`~/.local/bin/claude-meta` with `muse-ember-1.1`. The launcher loads its key
from macOS Keychain; no new API secret goes in the configuration or logs.
The same Work copy, system rules, settings, and read-only/MCP restrictions are
used; after an interrupted dev call, the fallback is told to inspect commits
and current files before continuing. Meta has at most 20 turns per launch and
shares the original engine call's wall-clock deadline.

`engine.meta_fallback` can disable it. `engine.meta_max_calls` defaults to 6
launches per Night (counted persistently beside the Night budget ledger);
`engine.meta_turn_cap` defaults to 20. These are execution limits, not a
currency estimate. An exhausted Meta budget returns to the ordinary quota
wait/error path. Meta failures do not recurse. The 8-point Night budget, 70%
weekly cap, and inability to verify the Ollama ledger still stop the entire
Night, as do the existing PR limits and Gates. An unavailable balance endpoint
is therefore not bypassed by failover. Shared web tools still require Ollama.

Before deployment, verify the existing `claude-meta` launcher and Keychain
access from the actual unattended scheduler context. Run one read-only
supervised fallback and verify its ledger and log before a production Night.
