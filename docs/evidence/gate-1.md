# Gate 1 — HOLD

**Current scope.** See the [implementation checkpoint](../plans/2026-12-19-1611-feat-prism-contract-validation-plan.md#resume-here) for the latest offline results. The probe counts below are historical. Mock Dhan responses and loopback OpenAlgo HTTP and WebSocket fixtures exercise client behavior only. Provider access, independent references and isolated RMS qualification remain outstanding.

Windows x64, Python 3.12.16, OpenAlgo 2.4.1. Offline checkpoint only.
From the implementation checkout run:

    uv sync --frozen --python 3.12
    uv run --frozen pytest tests/probes
    uv run --frozen python scripts/probe_contracts.py --manifest
    uv run --frozen python scripts/probe_contracts.py --offline
    uv run --frozen python scripts/probe_openalgo.py --offline

- R1/R2. Two SDK strategies on one synthetic NSE RELIANCE session closed six trades each. Opening equity 10000, closing 9995.88 with native defaults. This checks wiring only. Cash margin contention is covered by A1 below. Derivative margin and independent reference validation remain open. Map direction and rupee columns before metrics.analyse. Feed costs.trade_costs output into contract_note separately.
- R3/R4. Ten proposed windows use normalized fixtures only. Confirm listed dates and provider schema before U6. HTTP requests use an in-memory mock transport only. No credential loading is implemented. Historical and sandbox CLI flags are intentionally unavailable. Private reports are in the sibling prism-data directory.
- R5–R7. Candidate actions, strike signs, half steps, drift refusal and ambiguous recovery are local expectations. Neither RMS mode has passed sandbox qualification. Spot exits, stop protection, actual restart behavior and daily limits remain open.
- U6 requires Dhan historical Data API access and a fresh local access token. Keep credentials outside the repository and chat. Separate sandbox authorization, a server revision, exchange fixtures and ARM64 validation are also outstanding. No promotion.


## Offline follow-up

66 checks passed on Windows with outbound socket connections and DNS guarded during tests. Historical and sandbox CLI modes are disabled by operator choice. The ten-case dry manifest contains proposed payloads, not verified inputs. Do not use the mock ledger as authorization for actual calls.

| Case | Evidence | Remaining gate |
|---|---|---|
| A1 | tests/probes/test_portfolio.py, shared account with 150 allowed one simultaneous 100 margin reservation. Six Beta attempts rejected with account_margin. At 10000 both traded. | Repeat on derivative contracts and compare shadow isolation in sandbox. |
| A2 | test_spot_exit.py, both modeled routes reject changes to expiry, side, quantity, underlying and strike. | Prove actual server routing before dispatch. |
| A3 | Spot threshold, working stop, residual quantity and late fill simulated. | Broker stop placement and cancellation timing unknown. |
| A4 | test_recovery.py, JSON snapshot reloads, prior ownership, missing matches, duplicates, queued and uncertain results freeze. | No actual server restart or broker evidence. |
| A5 | test_session.py replays a loss-cap breach, kill switch, queued approval, scheduled exit, outstanding stops, offsetting contracts and a non-flat deadline. The fixture uses 15:14 IST for the cutoff and 15:45:30 IST for the critical alert. | Daily cap, kill switch, close schedule and emergency handling still require isolated evidence. |

SDK regression fixtures span June 2021 to March 2026. The SDK reports a June 2021 NIFTY lot of 75 before the plan's sequence starting at 50. Verify this against exchange notices before adopting any override. The independent reference check remains open. Use 6 November 2024 for the paired BANKNIFTY weekly probes since 13 November is the final weekly in the SDK calendar. The mock response shape and request dates remain hypotheses.

Gate decision stays HOLD for both RMS candidates. U6 requires explicitly enabled historical access. U12 needs independent sandbox isolation evidence and authorization. Keep M2–M6 gated pending operator freeze.
