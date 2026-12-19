# PRISM v1.5 implementation readiness

19 December 2026 · Conditional go for the contract spike only. Keep the shared engine and six gates. Do not freeze the design, trust historical performance, or connect an order path yet.

## Source map

Four exported index.html documents in the operator's Downloads/docs folder. SHA-256 prefixes identify the reviewed snapshots. The relative Markdown links in the phased plan do not resolve in this checkout.

- F&O Backtest + SandboxLive Execution Spec — 4B62A54FEE97
- OCI Deployment & CICD Spec — D313C925A53F
- End-to-End Flow Diagrams — F292EAA86A30
- Phased Implementation Plan — 7C9762C27B41

## Findings in build order

1. **Before Gate 1 closes, define what ten requests can prove.** Phased M1 and F&O §3.1 span date boundaries, weekly and monthly series, expiry codes, strike limits, two endpoints and network policy. Successful samples cannot establish every boundary or prove static IP policy. Budget ten requests, record uncovered cases as unknown, and require independent documentation or further authorized evidence before freeze.
2. **Before M2, reconcile the strike sign.** F&O §3.6 gives positive offsets the meaning OTM but subtracts the signed offset. With ATM 22,000 and step 50, +1 currently gives CE 21,950 and PE 22,050. Preserve the stated meaning by adding the signed offset, expecting CE 22,050 and PE 21,950. Check both sides at −1/0/+1, exact half steps and the OpenAlgo resolver. Resolve disagreement before mapping contracts.
3. **Before M3, remove future information from simulated fills.** F&O §3.2, ADR-003 and flow §3 classify gaps using future length and tail status. A quote arriving two minutes later could change whether a stop fired earlier. Proposed rule for simulation: use only elapsed missing minutes and Spot information available at each decision, carry eligible first and second minutes, synthesize thereafter, and never revise earlier fills. Keep retrospective labels separate. Repeat from raw prefixes with short, long and terminal continuations. Count observed, carried and synthetic trades separately. Decide whether carried prices qualify for the 95% gate before promotion.
4. **At M4, separate software correctness from trading eligibility.** Gate 4 and F&O goals conflate the two. A losing strategy must be reportable. Test pass, fail and insufficient evidence independently. Reserve the 40-day comparison for futures above one lot. OCI collection starts later.
5. **Before M5, make order ownership durable.** F&O §5.4 and the order-state diagram use a time window and symbol, side and quantity. Two sequential identical orders can match the same fill. Record a pre-send baseline and broker ID ownership, exclude attributed IDs, require unique proof, and freeze ambiguous cases across restart. Never resend an unknown order. Test zero, one and multiple matches including an earlier owned fill.
6. **Before M5, resolve late stops and timeout semantics.** F&O SLOs and §5.4 allow five seconds for cancellation yet require flatten within two. An unconfirmed stop may still fill after a market exit. Persist unresolved protection, block entries, alert immediately and reconcile stops, fills and remaining broker quantity before any competing exit. Test a late acknowledgement beyond ten seconds with a simultaneous fill. Operator decision required on the exposed interval and whether two seconds measures initiation or confirmed flatness. Keep live disabled pending a rehearsed policy.
7. **Before M6, isolate deployment authority.** OCI §§2–5 grants CI SSH as the runner user. Denying HTTPS does not prevent local secret access. Use separate principals, a restricted release command and independently approved revisions. Test denied shell, secret, trading data and arbitrary revision access, plus off-hours rollback to the prior verified revision.
8. **Before live, establish emergency coverage.** F&O scope and §§5.2–5.4 assume no screen watching while OCI §6 relies on a phone response. Rehearse 403, queued approval, stale books, a missed alert and non-flat close with a named responder. Show mode, outstanding orders, quantities and freeze reason in status. Flatten succeeds only on confirmed flat with no working orders. Refuse unfreeze with unresolved discrepancies, pending approvals, KILL or day locks. If coverage is unavailable, remain in simulation.

## Review boundary

Coherence, feasibility, product, scope, interaction design, security and adversarial reviews covered the four exports. No independent cross-model CLI was available. These are proposed resolutions in a companion document. The exports remain unchanged. External API behavior, exchange rules, compliance, safety and performance remain unverified.
