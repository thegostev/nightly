# Post-mortem — first scheduled Night failed to start

**Status:** Resolved (`bin/start.sh` fix + regression test)
**Severity:** SEV-3 — one Night lost; no data loss, no writes to any repo, Linear or GitHub
**Date of incident:** 2026-12-14 00:01 (Europe/Oslo)
**Author:** Nightly audit
**Blameless review:** Yes

---

## 1. Summary

The Apple Shortcut **"Nightly coder"** fired on schedule at 00:01:02 but the Night
never started. `bin/start.sh` aborted at setup check 4 because `rex` was not on the
Shortcut's `PATH`. Nothing ran: no Rex session, no Night log, no work copy, and no
call to the engine, Linear or GitHub. The lost Night wrote nothing anywhere except a
Shortcuts run event marking the automation as failed.

Root cause: the Rex CLI ships inside the RexServer app bundle
(`~/Library/Application Support/com.superlogical.rex/RexServer/...`) and is injected
into `PATH` only for terminal sessions opened by Rex. The Shortcut runs the script
from a system `PATH`, where `rex` does not exist. `start.sh` assumed "Rex lives in
Homebrew" and only checked `command -v rex`.

## 2. Impact

- **One Night lost — the first scheduled one.** The Shortcut was created
  2026-12-13 13:02; this was its first automated trigger.
- **No side effects:** no work copies, no commits, no branches, no Pull Requests,
  no Linear writes, no project update. The `nightly` lock file was not held.
- **No alert:** the automation's notifications are disabled (`shouldNotify = 0`),
  setup failures write only to stderr, and the Night report comes from
  `nightly.py`, which never launched. Detection was incidental, ~10 hours later.
- All five Nights on 2026-12-13 were manual `--dry-run` runs inside a Rex terminal;
  none exercised the Shortcut's shell environment.

## 3. Timeline

| Time | Event | Evidence |
|---|---|---|
| 2026-12-13 10:53–12:33 | Five manual dry-run Nights, all launched from a Rex terminal. | `~/Library/Logs/nightly/nightly-1213.log` |
| 2026-12-13 13:02:42 | Shortcut "Nightly coder" created, one action (Run Shell Script), automation daily 00:01. | Shortcuts DB, `ZSHORTCUT` 23 / `ZTRIGGER` 4 |
| 2026-12-14 00:01:02.896 | Automation fires: `name: Nightly coder, actions: 1, automationType: WFTimeOfDayTrigger`. | unified log, `BackgroundShortcutRunner` |
| 00:01:03.392 | zsh 571 runs the Shortcut script (`cd` into the repo, `rex kill`, `./bin/start.sh`). | unified log |
| 00:01:03.438 | zsh 574 starts `bin/start.sh`. | unified log |
| ~00:01:03.5 | `start.sh` exits 2 at step 4: `rex` not found. Shortcut run event recorded as failure (outcome 2). | Shortcuts DB, `ZSHORTCUTRUNEVENT` 26 |
| 00:01–00:10 | No Rex client connected, no session `nightly-1214`, no log, no work dir. | Rex server log (zero entries in the hour), `rex ls`, filesystem |
| 2026-12-14 ~10:18 | Detected during a manual audit of the night. | this audit |

The Shortcut action is:

```zsh
#!/bin/zsh -l
cd "/Users/harald/Documents/Obsidian/Heim/agents/nightly/nightly" || exit 1
rex kill "nightly-$(date +%m%d)" 2>/dev/null
./bin/start.sh
```

## 4. Root cause

`bin/start.sh` step 4 contained:

```zsh
command -v rex >/dev/null 2>&1 || fail "rex is not on PATH. Nothing done."
```

and step 0 extended `PATH` only with `/opt/homebrew/bin` and `~/.local/bin`. On this
Mac there is no `rex` in either directory, in `/usr/local/bin`, or in any zsh
profile. The only CLI binary is:

```
$HOME/Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS/rex
```

Rex adds that directory to `PATH` for terminal sessions it opens. The Shortcut is
launched by `siriactionsd`, not by Rex, so it gets the system `PATH`.

Verified:

- `env -i HOME=$HOME /bin/zsh -lc 'command -v rex'` → not found.
- With the exact `PATH` `start.sh` builds (`/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:$HOME/.local/bin`)
  → not found.
- All other setup checks pass on the Mac mini: secrets file readable,
  `NIGHTLY_HOST=Haralds-Mac-mini` matches, Python 3.13.15 present, lock free.

### 5 Whys

1. Why was there no Night? `start.sh` exited 2 during setup.
2. Why did it exit 2? Its `command -v rex` guard failed.
3. Why was `rex` not found? The CLI is not on any non-interactive shell's `PATH`;
   it lives in the RexServer bundle and is injected only into Rex terminals.
4. Why did the script assume otherwise? The comment "Rex lives in Homebrew" came
   from an earlier install; manual runs were always started from a Rex terminal,
   which masked the difference.
5. Why went unnoticed? The failure path is silent: no Night log, no Night report,
   and the automation's notifications are off. No "Night started" liveness check
   exists.

## 5. Contributing factors

- **Manual verification inside Rex.** Every prior run inherited Rex's `PATH`, so
  the Shortcut's environment was never exercised.
- **Silent failure path.** `start.sh` writes errors to stderr; the Shortcut's
  Run Shell Script action surfaces them only as a failed run event (and this
  automation has notifications disabled). The Shortcut's own `rex kill` line also
  failed (exit 127) but was silenced by `2>/dev/null` and did not stop the script.
- **No liveness signal.** Nothing checks "did a Night start tonight?" — neither a
  heartbeat log nor a "session started" notification.
- **No automated test for the launcher's Rex lookup.** `tests/test_launcher.py`
  put a fake `rex` on `PATH`, which matched the assumption instead of challenging it.

## 6. Detection

Incidental — a manual audit the next morning. There was no automated detection.
Mean time to detect was bounded only by the next time someone looked.

## 7. Resolution

- `bin/start.sh` step 4 now resolves the CLI explicitly, in order:
  1. `$REX` (explicit override),
  2. `command -v rex` (Rex terminal, Homebrew install),
  3. the RexServer bundle (`Versions/Current`, then any installed version).
  `rex new` is invoked as `"$REX" new`.
- Regression test `test_finds_rex_in_app_bundle_when_not_on_path` runs the launcher
  with a system `PATH` and a fake bundle, and asserts one session is requested.
- The fix is in the local checkout the Shortcut runs, so the next trigger
  (2026-12-15 00:01) uses it; it is pushed to `origin/main`.

## 8. Action items

| # | Action | Status |
|---|---|---|
| 1 | Resolve `rex` from the RexServer bundle in `start.sh` | Done |
| 2 | Regression test for the bundle fallback | Done |
| 3 | Remove the now-dead `rex kill` line from the Shortcut, or keep it (harmless no-op) | Open |
| 4 | Write `start.sh` setup failures to `~/Library/Logs/nightly/start-MMDD.log` | Open |
| 5 | Add a "Night started" liveness check / enable failure notifications for the Shortcut | Open |
| 6 | Optional belt-and-braces: symlink the bundle CLI into `/opt/homebrew/bin/rex` | Open |
