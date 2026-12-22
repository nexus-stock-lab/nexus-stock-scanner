# GitHub-native checkpoint recovery

The existing v3 paper rules, session calendar, 23:45 JST winter first
checkpoint, delayed-price window, R:R, approval and registration boundaries
remain authoritative. No market data or ledger is written by the watchdog.

`NEXUS Checkpoint Recovery` now runs on its own weekday schedule, including
the old 09:00 UTC preparation time, checkpoint start hours (both DST regimes)
and 20-minute backup checks. GitHub's schedule delivery can be delayed; the
existing bounded wake job and source-review completion are independent triggers.
Every automated Market Scan launch passes through a short concurrency group
and checks the active Market Scan and official source review jobs, remote main
revision, valid frozen plan, and receipt before dispatch. The existing trade
ledger lock continues to serialize writers. Empty but valid plans also require
receipts. An early checkpoint launch waits for the existing 16-minute data
delay; no new checkpoint or extension of the registration window is introduced.

The watchdog's Actions summary identifies missing research, prospective plans,
live checkpoint recovery, expired missing plans, verified receipts, prices,
entry/R:R decisions and registration counts. A completed GitHub job without a
verified receipt is not considered completion. An existing trade can only be
recounted in a retry using its original validated ledger and archived quote;
the trade itself is never inserted again. Corrupt persisted proofs fail closed.
The existing position tracking phase is called after the market close if a
position still lacks complete close coverage. No retroactive entries, approval,
orders, new data subscription or manual ledger edits are performed.

To diagnose: open Actions → NEXUS Checkpoint Recovery → watchdog summary.
The manual workflow can run the same gate with `watchdog=true` or request
preparation only. The existing read-only diagnostic mode remains available
with `watchdog=false` or a diagnostic slot.
