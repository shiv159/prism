from datetime import date
import re


HOST_VERSIONS = {"openalgo": "2.4.1", "pandas": "2.3.3", "numpy": "2.4.4"}


def make_permissions(strategy, purpose, session, recurring):
    if recurring and session is not None:
        raise ValueError("Choose one sandbox mode")
    if session is not None and type(session) is not date:
        raise ValueError("Sandbox requires an IST session date")
    mode = "recurring" if recurring else "single_date" if session else "none"
    record = dict(
        permissions_version=2, purpose=purpose, sandbox_mode=mode,
        sandbox_session=session.isoformat() if session else None,
        rms_names=[f"Prism_{strategy}_{side}" for side in ("CE", "PE")] if mode != "none" else None,
        orders_enabled=mode != "none", live_enabled=False, offline_only=purpose == "offline",
    )
    release_permissions(record)
    return record


def release_permissions(release):
    version = release.get("permissions_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("Unsupported permission version")
    session = release.get("sandbox_session")
    mode = release.get("sandbox_mode", "single_date" if session else "none")
    purpose = release["purpose"]
    orders = release["orders_enabled"]
    offline = release["offline_only"]
    live = release["live_enabled"]
    field = "rms_names" if version == 2 else "rms_ids"
    binding = release.get(field)
    if (purpose not in ("offline", "analyzer") or live is not False
            or offline is not (purpose == "offline")
            or mode not in ("none", "single_date", "recurring")
            or orders is not (mode != "none")
            or (version == 2 and ("rms_ids" in release or field not in release
                                 or "sandbox_mode" not in release or "sandbox_session" not in release))
            or (version == 1 and "rms_names" in release)):
        raise ValueError("Invalid release permissions")
    if mode == "none":
        if session is not None or binding is not None:
            raise ValueError("Log-only release cannot bind an RMS pair or session")
    else:
        if purpose != "analyzer" or not isinstance(binding, list) or len(binding) != 2:
            raise ValueError("Sandbox requires Analyzer and a CE/PE pair")
        if version == 2:
            ce, pe = binding
            if (not isinstance(ce, str) or not re.fullmatch(r"Prism_[A-Za-z0-9][A-Za-z0-9_.-]*_CE", ce)
                    or ce == "Prism_smoke_CE" or pe != ce[:-2] + "PE"):
                raise ValueError("Invalid RMS names")
        elif any(type(i) is not int or i <= 0 for i in binding) or binding[0] == binding[1]:
            raise ValueError("Invalid RMS IDs")
        if mode == "recurring":
            if session is not None:
                raise ValueError("Recurring sandbox cannot specify a date")
        elif not isinstance(session, str) or date.fromisoformat(session).isoformat() != session:
            raise ValueError("Sandbox requires an ISO session date")
    return purpose, session, binding, mode, orders, live, offline, version
