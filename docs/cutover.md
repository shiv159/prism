# Offline cutover review

**Blocked for every strategy.** Legacy sessions retain their tracking and authorization rules. The default export still builds a Prism directory. Request a standalone offline file with both `--execution-owner openalgo` and `--format single-py`. The [hosting guide](openalgo-hosting.md) describes the limits of the fixture adapter. No transition or live authority follows from a local test.

## Record a baseline

Run from the checkout in the locked Python environment.

```powershell
python scripts/audit_cutover.py
python scripts/audit_cutover.py --check
python -m pytest tests/option2/test_execution_boundary.py tests/option2/test_session_wiring.py tests/option2/test_export.py -q
```

The first command prints a JSON inventory. The second returns 1 while field checks remain outstanding, even for an empty local inventory. Keep it out of passing CI requirements. Both commands only inspect local files and Git metadata.

Archive the report privately outside Git per strategy and release. Save the tracked binary diff against HEAD separately and review all untracked inputs. The report records only the diff digest and untracked count. Retain the original lockfile, configuration, prepared snapshots, release and receipt, server revision, installed host dependencies, account alias, dedicated CE and PE IDs, schedule inventory, responsible operator and rollback owner. Preserve the tested digests and prior verified release independently.

## Review one pair

1. Follow the [parity runbook](parity-runbook.md). Keep failed days and missing measurements visible. Require independent host identity, monitoring and RMS exits. Compare recorded evidence only.
2. Before any separately authorized handoff, freeze new entries and disable legacy scheduled starts. Reconcile both IDs, unresolved intents, runs, orders, fills and positions by exact contract. Require no outstanding orders and confirmed flatness. Record exclusive ownership before enabling a new owner.
3. Require strategy-specific 4B, A–E and migrated consumers before announcing deprecation. Preserve the current defaults through a compatibility release. A future retired command must fail closed with migration guidance.

## Rehearse rollback

The boundary tests use synthetic RMS snapshots and temporary guard state. They exercise the following checks without restoring files or changing schedules.

Freeze entries and retain RMS exit management and alerts. Reconcile both sides, including unknown acknowledgements and earlier runs. Disable hosted starts. Never replay an intent. A stopped script proves nothing about exposure. Hold on a replaced run, wrong contract, outstanding order, unresolved alert or uncertain flatness. Only after verified closure and documented transfer to one owner, compare the prior artifact and lockfile with independently trusted hashes before restoration. Keep schedules disabled pending separate authorization.

## Review dependencies before each removal

The numbered references match [Task 10](superpowers/plans/2026-12-23-prism-research-and-openalgo-export.md#10-retire-code-in-dependency-order). Values are relative paths and one-based line numbers. Text matches include definitions, historical notes and ambiguous terms. Check aliases, dynamic imports, generated packages and external schedules separately. Retain isolation checks and their callers. Review shared dependencies independently.

Port equivalent tests first. Review each row separately with its CI and documentation changes. Run the full offline gate, default CLI import checks and historical verification fixtures after each change. Rebuild preparation and research manifests when source fingerprints change. Preserve prior environments and revert the affected change on regression.
