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

The initial fix in `bad0f88` replaced the client with direct HTTP calls.
The revised operating policy restores the Claude Code client inside Rex,
with Ollama primary and Meta as the sole fallback. The primary command starts
with `ollama launch claude --model deepseek-v4.1-flash:1214-cloud`. Nightly
appends unattended flags, the tool policy and the ticket prompt.

Both paths use fresh temporary profiles, disable session persistence and
ignore interactive settings. Strict MCP configuration limits errands to the
Heim web server. The launcher filters inherited provider credentials and
removes its temporary profile on exit. Existing transcripts remain untouched.

Session exhaustion or a recognized upstream failure can trigger Meta
(`muse-ember-1.1`), limited to six launches per Night and 20 turns per
launch. Neither provider may bypass the overall Night or weekly budget.
The Meta allowance persists across restarts.

Live Rex checks returned the exact synthetic answer from both providers.
The primary call reached the local Ollama daemon. Simulated session
exhaustion triggered one live Meta request. No matching transcript or
Codex thread was found for the scratch directories after the checks.

For the next scheduled run, check the Night log for the primary command
and any explicit `engine failover` lines. Investigate any new transcript
for a fresh work copy separately from imports of older history.
