# Nightly

Nightly is Alex's overnight developer. Every night at 00:01 an Apple Shortcut starts
it in one Rex session. It asks Linear for the best ready Ticket, works it in a fresh
work copy with Claude Code headless on Ollama, runs the repo's Gates, and opens a green
PR. Then it takes the next Ticket. **M2 stops at the PR: nothing is merged.**

<img width="2048" height="2048" alt="Gemini_Generated_Image_acsxe9acsxe9acsx" src="https://github.com/user-attachments/assets/a8d24031-8a40-4b1e-8d7b-6e79999cdb01" />

It is Familiar's sibling. Familiar reacts to a delegated Ticket and stops at a draft PR.
Nightly picks its own Tickets on a schedule.

## M2 flow

```
Shortcut (00:01) -> bin/start.sh -> rex new nightly-MMDD --keep-open -> nightly.py
  window:    start/end from nightly.toml; no new Attempt with < 45 min left
  pick:      ask Linear before every Attempt (no local queue)
             team LAG, ready-for-agent, Backlog/Todo, no ready-for-human,
             not delegated, no open blockers, no open children
             rank by Tier (Maintenance; open Making; closed Making; other),
             then Linear priority (none last), then oldest
  route:     repo:<name> label first, then Linear project -> Heim/agents/repos.toml
             unroutable Ticket: one comment naming the missing repo: label
  work:      fresh worktree from origin/main on nightly/<id>-<slug>
  engine:    ollama launch claude ... --settings <deny list> --max-turns 150
             --append-system-prompt <shared rules + Stack guide> -p <prompt>
  gates:     commits exist, no uncommitted tracked changes, protected paths,
             PR <= max_changed_lines, each commit <= 200 counted lines,
             a test change unless docs only, repo checks (2 fix rounds)
  ship:      push the branch, gh pr create "Fixes LAG-n: ...", wait for green CI
  stopped:   draft PR, ready-for-human, Todo and a comment with the reason
  brake:     3 Stopped Attempts in a row end the Night with exit code 1
  repeat:    next Ticket until the queue is empty, the Night ends, or < 45 min left
```

`--dry-run` does everything except push and Linear writes. `--pick-only` prints the
ranked queue with each Tier and every skip reason. `--issue LAG-n` runs one Ticket by hand.

## Files

| File | What |
|---|---|
| `nightly.py` | The supervisor, Queue, Registry, Engine, Gates, GitHub, Tracker and Night. Python stdlib only (3.11+) |
| `nightly.toml` | Night settings, model and launch line, Gate limits. No repo list |
| `nightly.env.example` | Copy to `~/.secrets/nightly.env` |
| `bin/start.sh` | Host + lock check, then one Rex session. The Shortcut calls only this |
| `tests/` | A whole Night in-process: fake Linear, fake engine, bare git origin, fake gh, fake clock |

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
Brake (M2+), **2** setup error (host, lock, secrets, Registry, Rex).

## Tests

```bash
python3.13 -m unittest discover -s tests -v
```

The tests run a whole Night in-process with fakes at the edges only. They assert
outcomes: what reached the bare origin, which PRs the fake `gh` saw, what the Night
logged. No Ollama, Linear or GitHub call is made.

## Not in M2

- No merge, deploy, Smoke test or Linear Done (M3).
- No Quota Pause or Night report (M4).
- No Sub-ticket splitting or Paused-first resume (M4/M5).
- A Stopped Ticket is not retried that Night: it gets `ready-for-human`, moves to Todo
  and is skipped by the next Queue query.
