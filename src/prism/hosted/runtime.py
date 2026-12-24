"""Shared decision loop for offline fixtures and externally approved observations."""

from copy import copy
from urllib.parse import urlsplit

from prism.core.context import compute_decision_id
from prism.core.decisions import ts_to_ist_date
from prism.core.registry import resolve_inputs
from prism.hosted.feed import iter_closed_bars
from prism.hosted.policy import check_host_policy
from prism.parity.replay import replay


class _Tape:
    def __init__(self, recorder):
        self.recorder = recorder
        self.prefix = []

    def append(self, event):
        self.recorder.append(event)
        if event["type"] == "bar":
            self.prefix.append(event.copy())


def run_hosted(release, rule, approval, client, clock, recorder, guard=None):
    if getattr(client, "offline_fixture", False) is not True:
        raise ValueError("Requires an offline fixture")
    return _run(release, rule, approval, client, clock, recorder, guard)


def _run(release, rule, approval, client, clock, recorder, guard=None):
    now = clock()
    purpose = check_host_policy(release, approval, now)
    day = ts_to_ist_date(now)
    if release.get("strategy_id") != rule.id or (
        purpose != "observe" and getattr(client, "offline_fixture", False) is not True
    ):
        raise ValueError("Requires a matching rule and offline fixture")
    endpoint = urlsplit(client.ws_endpoint)
    if (
        endpoint.scheme not in ("ws", "wss")
        or endpoint.hostname not in ("localhost", "127.0.0.1", "::1")
        or not endpoint.port
        or endpoint.username is not None
        or endpoint.query
        or endpoint.fragment
        or client.bucket_clock not in ("adapter_wall", "sdk_timestamp")
        or not client.provider
        or not client.adapter_version
    ):
        raise ValueError("Invalid fixture endpoint or provider")
    sandbox = purpose == "sandbox"
    if sandbox != (guard is not None):
        raise ValueError("Guard is exclusive to sandbox")
    if sandbox:
        from prism.hosted.rms import reconcile_pair, request_start

        binding = client.binding

        def bound(b):
            return all(
                b.get(k) == release[k]
                for k in ("account_alias", "rms_ids", "rms_config_digest")
            )

        if not bound(binding):
            raise ValueError("RMS binding mismatch")
        cfg = binding["config"]
        expected = dict(
            underlying=rule.underlying,
            exchange=rule.exchange,
            product=rule.product,
            expiry_policy=rule.expiry_policy,
            offset=rule.strike_offset,
            entry_until=rule.entry_until,
            exit_at=rule.exit_at,
            cutoff=rule.square_off_cutoff,
            sl_pct=rule.option_sl_pct * 100,
            target_pct=rule.option_target_pct * 100,
            overall_sl_mtm=rule.overall_sl_mtm,
            slippage_reserve=rule.slippage_reserve,
        )
        if (
            any(cfg.get(k) != v for k, v in expected.items())
            or rule.lots != 1
            or rule.max_daily_loss != 5000
            or rule.max_trades_per_day != 2
            or rule.fee_reserve != 100
        ):
            raise ValueError("Frozen risk or execution settings differ from RMS")
        checked = copy(guard)
        checked.clock = clock
        checked.authority = lambda d, b: (
            guard.authority(d, b) is True
            and bound(b)
            and check_host_policy(release, approval, clock()) == "sandbox"
        )

        def monitor():
            state = reconcile_pair(client.rms, binding, day, guard=checked)
            recorder.append(
                dict(
                    type="reconciliation",
                    alerts=state["alerts"],
                    flat=state["flat"],
                    eligible=state["eligible"],
                    ts=clock(),
                )
            )
            return state["eligible"]

    tape = _Tape(recorder)
    try:
        recorder.append(
            dict(
                type="metadata",
                origin_run_id=release["origin_run_id"],
                strategy_id=rule.id,
                config_fingerprint=release["config_fingerprint"],
                release_digest=release["sha256"],
                host_script_id=release["host_script_id"],
                purpose=purpose,
                provider=client.provider,
                adapter_version=client.adapter_version,
                bucket_clock=client.bucket_clock,
                history_source=getattr(client, "source", "fixture"),
                ts=now,
            )
        )
        if sandbox and not monitor():
            recorder.append(
                dict(type="halt", reason="pair_not_ready", available_ts=clock())
            )
            return
        remaining = approval.get("max_decisions")
        if remaining is not None and (sandbox or type(remaining) is not int or remaining < 1):
            raise ValueError("Invalid observation limit")
        for bar in iter_closed_bars(client, resolve_inputs(rule), clock, tape):
            try:
                check_host_policy(release, approval, clock())
            except ValueError:
                recorder.append(
                    dict(type="halt", reason="authority_expired", available_ts=clock())
                )
                break
            row = replay(tape.prefix, rule)[-1]
            # Earlier closed bars remain inputs, never candidates for another start.
            tape.prefix[-1]["warmup"] = True
            if hasattr(client, "check"):
                client.check()
                if clock() - bar.ts - 60 > 5:
                    recorder.append(
                        dict(type="halt", reason="stale_decision", available_ts=clock())
                    )
                    break
            signal = row["signal"]
            did = compute_decision_id(
                session_date=day,
                strategy_id=rule.id,
                strategy_version=rule.version,
                config_fingerprint=release["config_fingerprint"],
                underlying=rule.underlying,
                bar_ts=bar.ts,
                direction=signal["direction"] if signal else 0,
            )
            recorder.append(dict(row, type="decision", decision_id=did))
            if remaining is not None:
                remaining -= 1
                if not remaining:
                    break
            if sandbox and signal:
                contract = client.contract(signal.copy())
                if (
                    contract["opt_type"] != signal["side"]
                    or contract["strike"] != signal["strike"]
                ):
                    raise ValueError("Contract intent mismatch")
                decision = dict(
                    decision_id=did,
                    ts=bar.ts + 60,
                    feed_ts=row["as_of_ts"],
                    contract=contract,
                )
                result = request_start(decision, binding, client.rms, checked)
                recorder.append(
                    dict(
                        result,
                        type="ack" if result["status"] == "started" else "gate",
                        decision_id=did,
                    )
                )
                if (
                    result["status"] == "unknown"
                    or result.get("alerts")
                    or result.get("exact_match") is False
                ):
                    break
    finally:
        try:
            if sandbox:
                monitor()
        finally:
            client.close()
