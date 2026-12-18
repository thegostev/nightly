# 0015 - Finish runnable features within one Night budget

Accepted 18 December 2026. Amends ADRs 0001, 0007 and 0013. Keeps the
dependency, merge and parent closure rules of ADRs 0003, 0011 and 0014.

## Context

The 16 December Night attempted 34 issues and opened seven regular PRs and
one draft. On 17 December, fourteen units waited for review capacity and the
scheduler skipped Errands. On 18 December it reported four regular PRs and
ended at 00:16. Two drafts occupied two of Mowa Trawa's three slots. None of
these Nights waited for quota. The earlier threshold covered only children,
and the count could go stale for the rest of the Night.

The objective is to finish a feature as far as review permits, keep independent
work moving, and bound shared Ollama usage. There is no minimum PR count.

## Decision

1. **Finish a feature first.** Apply existing eligibility and routing rules.
   Resume a Pause first. Stay with the active parent while a sibling can run.
   Otherwise prefer a decomposed feature with the fewest unfinished children.
   Use the existing tier, priority and age order for ties. Work standalone
   tickets once no child is runnable. A new split becomes the active parent.
   Reconstruct progress from Linear after restart. A dependency still requires
   completion or explicit cancellation. No stacked PRs. Keep auto-merge off
   in the Registry. A parent closes only after reconciliation confirms all
   its planned units are Done or canceled.
2. **Limit open work.** Admit up to ten regular Nightly PRs per repository
   and twenty across distinct registered GitHub repositories. This applies to
   standalone work too. Count only open heads under `nightly/`. Reserve a
   separate pool of three drafts per repository. When full, retain a stopped
   unit on its pushed branch and record the reason in Linear. Nothing is
   merged or closed to free a slot. Emergency reverts retain their existing path.
3. **Refresh evidence.** Read GitHub on each development selection and again
   before publication. Incomplete counts prevent new regular PRs. Defer a
   duplicate issue or a planned file collision with another Nightly PR,
   including a draft. Check actual changed paths before publishing. Preserve
   a late conflict as a Pause and continue with other work. Counts are snapshots.
   Another writer can change GitHub between a check and a write.
4. **Use idle time.** When no dev work can start, run one eligible Errand
   through the existing claim lock, permissions and single Result path.
   Read Linear and check dev capacity again before another Errand. End when
   neither can run. Set `kinds.fallback_when_deferred = false` to suppress
   Errands when dev work is deferred. This decision enables the fallback
   by default in place of the earlier staged rollout proposal.
5. **Spend at most eight percentage points of weekly allowance per Night.**
   The first weekly balance observed sets the baseline. Charge the change in
   account usage, including concurrent consumers. The 70% weekly brake also
   applies. A Night starting at 7.6% stops by the 15.6% threshold, with a
   0.1 point reserve initiating the stop at 15.5%. The earlier brake wins.
   A five-hour session reset, retry, second launch or manual issue run cannot
   renew the Night budget. The local date identifies the 00:01–06:00 Night.
   No fresh Attempt may start after 05:15.
6. **Enforce outside the model.** Keep a date-specific ledger under
   `~/Library/Application Support/nightly/` outside the checkout. The Night
   lock serializes writers. Replace the ledger atomically. Check before
   selection, before every engine launch, every five seconds during calls
   and on return. This includes plans, fixes, Errands and model-backed dry
   runs. Stop on missing or invalid readings, a weekly reset, regression or
   unreadable ledger. Interrupt an active model process group at the stop,
   preserve committed development work through the Pause path and release
   an interrupted Errand claim. There is no automatic spend retry that Night
   after the allowance is consumed.

## Consequences and verification

The provider reports shared usage after consumption. Polling plus a reserve
cannot guarantee a provider-side hard ceiling while a request is in flight.
A meter delay can cause overshoot. A shared consumer can end Nightly early.
A provider reservation or a separate account with a hard allowance would
be required for an exact bound. The ledger contains usage and reset data only.
It carries no issue queue or model content.

The report separates PRs awaiting review from production shipments. Check
the next Night's report against GitHub and the ledger. Verify that a capped
queue permits one eligible Errand, a newly freed unit wins the next pass and
a dependent unit waits for its blocker. Monitor draft age and review workload.
To reduce capacity, lower the PR limits or turn off fallback. Keep the budget
and the ledger intact. Never merge drafts just to recover capacity.

Implementation and tests are tracked by LAG-1506, LAG-1507, LAG-1508,
LAG-1509 and LAG-1468.
