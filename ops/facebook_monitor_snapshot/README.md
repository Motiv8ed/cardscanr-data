# Facebook monitor snapshot — 29 Nov 2026

Read-only snapshot of the live PC sources that label Facebook CDP / Page identity status. Staged so a Cursor cloud agent can implement ticket `FB-CDP-DOWN-20261129` (Andy-approved t1059u, item 3). This commit does **not** contain the fix.

Captured from Motiv8ed (machine `2b76a077-8723-4d8f-a45b-8293febe35e0`) at about 9:14 AM AEST (Australia/Brisbane, UTC+10) on 29 Nov 2026. SHA-256 values below are of the original PC files; the copies in this folder were verified to match.

## PC origin paths and hashes

| Snapshot file | PC origin | SHA-256 |
| --- | --- | --- |
| `grok_monitor_20261018.py` | `D:\DevCache\Temp\grok_monitor_20261018.py` | `c80a96328cc9de478aad2ef043106a7e801b415c0052b0b1f34688b5ea0cdbf6` |
| `facebook_identity_context.py` | `D:\CardScanR-Ops\facebook_coordinator\facebook_identity_context.py` | `bbb7694536950dd6e0e183bfdcf6a6b9129e52213121b9d6ee179bab51d03e61` |
| `facebook_ops_reads.py` | `D:\CardScanR-Ops\facebook_coordinator\facebook_ops_reads.py` | `900b5438f8a7ec4f249b39567050ef9ff2498e3be7b074b51b15b9136603fc87` |
| `facebook_page_identity.py` | `D:\CardScanR-Ops\facebook_coordinator\facebook_page_identity.py` | `47a59ce879d9bd0bf491dd4b7a2995e7ff8ed36d56226770f01717812a228126` |
| `cdp_session.py` | `D:\CardScanR-Ops\facebook_coordinator\cdp_session.py` | `e16d7bd7fe6d69a97d0efbc722e3e96782095cc395c370a66d5c8ad4b7012fb1` |
| `facebook_browser_lease.py` | `D:\CardScanR-Ops\community_growth_os\discovery_recall\facebook_browser_lease.py` | `8436d6d3571299c0c73953222283718eccd22c628bfba5a1cd94f0c7efaf8889` |

`facebook_browser_lease.py` is a driver import (lease acquire/release). The ticket's required behaviour says the lease must always be released on CDP_DOWN / NO_FB_TAB / EVAL_ERROR. It is included for context and tests; the labelling bug itself is in the identity path below.

Secret-scan of these files found no tokens, passwords, cookies, API keys, page access tokens, emails, phone numbers, or personal profile paths beyond ordinary `D:\` paths. No sanitisation was required. Public CardScanR Page / Business IDs and public facebook.com URLs were left as in the source.

## How `not_page` is emitted when the port is down

1. Driver `grok_monitor_20261018.py` line 28 calls `ops._identity_summary()`. Line 29 treats any missing/false `asPage` as `out["aborted"]="not_page"` and raises `SystemExit`. The `finally` block (lines 37–40) still tries `restore_page_home()` and then releases the lease.
2. `facebook_ops_reads.py` `_identity_summary` (lines 449–452) returns `summarize_identity(probe_live_context())`.
3. `facebook_page_identity.py` `probe_identity` (lines 127–137) already distinguishes a down port: `_cdp_json("/json/version")` failure sets `verdict="FAILED_CLOSED_CDP"`, `cdp_reachable=False`, `asPage=False` (it also sets `login_wall=True`, which is misleading).
4. `facebook_identity_context.py` `probe_live_context` (line 78) calls `probe_identity()`, then still calls `cdp_session.evaluate_sync` (lines 79–94). When the port is down that raises, and the handler **overwrites** the status as `verdict="FAILED_CLOSED_EVAL"`. The same `FAILED_CLOSED_EVAL` is also used for a missing FB tab and for a real evaluate error (`facebook_page_identity.py` lines 139–146, and `cdp_session.facebook_page_target` at lines 22–27).
5. `summarize_identity` (lines 187–196) keeps `verdict` and `asPage` but **drops** `error` and `pageProbe`, so the driver never sees `FAILED_CLOSED_CDP`.
6. The driver therefore reports a crashed browser as `not_page`.

The required fix (see `/workspace/cardscanr_ops/cursor_tasks/FB-CDP-DOWN-20261129.md`) is to add distinct `CDP_DOWN`, `NO_FB_TAB`, and `EVAL_ERROR` statuses, keep error and pageProbe in the summary, skip restore/navigation on those three, always release the lease, and unify the two FB-tab pickers. Do not change live PC files from this snapshot; apply the reviewed diff later.

## Line endings

This repository's `.gitattributes` sets `*.py text eol=lf`. Five of the six PC files were CRLF; `facebook_browser_lease.py` was already LF. The SHA-256 values above are of the original PC bytes. Git blobs after LF normalisation:

| Snapshot file | Git blob SHA-256 (LF) |
| --- | --- |
| `grok_monitor_20261018.py` | `9fb7a749b5b0967bdc2e94dd052a8f91c721e2dc93728fff69405d49d04c116f` |
| `facebook_identity_context.py` | `162e91cf4bc91f4db316a971b0ce06ea7b69e38ad8023a1713eb478ebd666124` |
| `facebook_ops_reads.py` | `25b0084fe9ce720b1897afa93023905133a77dfb423074ab2997c7b0936dfca6` |
| `facebook_page_identity.py` | `cab79071836f74b7b47b58918277d8108e0f4398b9244017c6ff48cdc26b65c3` |
| `cdp_session.py` | `3bc53318b79dde193f555a1eee72b774ef4a4e3a556dae859b2bb777bd6f53f9` |
| `facebook_browser_lease.py` | `8436d6d3571299c0c73953222283718eccd22c628bfba5a1cd94f0c7efaf8889` (unchanged) |
