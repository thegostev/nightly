# Nightly sessions appeared in Codex

25 December 2026 · Europe/Oslo · Scheduled revision `77d07f9`

## Finding

Codex Desktop imported all 13 development sessions from the December 24 run.
Each corresponding rollout starts with `external-import-turn-1`. Nightly had
started Claude Code through `ollama launch claude`. That client saved local
session history even though Ollama served the model. Codex imported the
history, including the original prompts and working directories. A reply
inside an imported thread can then start a live Codex turn.

The launcher also allowed a separate Meta fallback on quota exhaustion or
upstream failure. Neither Night log shows a fallback. The prior tests required
the Claude launcher and tested fallback availability. They never required
Ollama to be the only inference path.

## Timeline and impact

- **Dec 24, 00:01–01:09.** The supervisor logged 53 engine starts, 13
  development attempts and 40 errands. It stopped at the nightly Ollama budget.
- **Dec 24, 00:12:56.** The example work copy opened under the Claude launcher.
  Its assistant messages identify DeepSeek. The PR was green by 00:14:03.
- **Dec 24, 11:10:45.** Codex recorded the example as an external import.
- **Dec 25, 00:01–00:50.** The supervisor ran 43 errands and no development
  attempts. The nightly Ollama budget stopped this run too.
- **Dec 25, 15:49.** The example thread received a follow-up question. Its
  first Codex token record appeared four seconds later.

Twelve of the 13 Codex thread counters showed zero tokens. The remaining
thread contained the follow-up. The records establish that task history
crossed into another client. They do not establish that the overnight work
consumed a Codex weekly allowance. Nightly measures changes in a shared
Ollama balance, so that ledger cannot attribute individual requests or
explain another service's billing.

## Correction and verification

The supervisor now runs a fixed Python worker. It posts directly to
`127.0.0.1:11434/api/chat`, ignores provider environment overrides and
rejects redirects. It cannot run a configured assistant command or fall
back to another provider. Plans have read-only file tools. Development
adds edits and commits. Errands retain gated Ollama web tools. The supervisor
still runs repository checks and handles Linear and GitHub.

Regression coverage includes redirect rejection, unavailable service, quota
exhaustion, credentials, protected files, tool permissions and commits. Live
Ollama checks used synthetic prompts for a file read, a scratch commit and
web-tool discovery. No production ticket was needed.

On the next scheduled run, check the Night log for `engine: Ollama /api/chat`
and the expected mode. Investigate any other engine line or new assistant
transcript for a fresh work copy. Existing history can still be imported.
Keep repository hooks and checks under review because those execute project
code independently of the worker.
