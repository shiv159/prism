"""Play recorded client calls in order without access to broker credentials."""

from collections import deque
from functools import partial
from datetime import timedelta, timezone
from types import SimpleNamespace
import json
import pandas as pd

from prism.plugin_runtime import Runtime


def recorded(queue, name, *args, **kwargs):
    if not queue:
        raise ValueError(f"Unexpected SDK call: {name}")
    event = queue.popleft()
    if (name, list(args), kwargs) != (event["method"], event["args"], event["kwargs"]):
        raise ValueError(f"SDK request differs: {name}")
    result = event["result"]
    if isinstance(result, dict) and "__frame__" in result:
        split = json.loads(result["__frame__"])
        frame = pd.DataFrame(split["data"], columns=split["columns"])
        frame.index = pd.to_datetime(split["index"], utc=True).tz_convert(
            timezone(timedelta(hours=5, minutes=30))
        )
        frame.index.name = "timestamp"
        if "dtypes" in result:
            frame = frame.astype(result["dtypes"])
            frame.index = frame.index.as_unit(result["unit"])
            frame.index.freq = result["freq"]
        return frame
    return result


def decisions(source, tape):
    output = []
    for session in tape:
        queue = deque()
        methods = {e["method"] for step in session["steps"] for e in step["reads"]}
        client = SimpleNamespace(
            **{name: partial(recorded, queue, name) for name in methods}
        )
        runtime = Runtime(source, client)
        bars = pd.DataFrame(session["bars"])[
            ["open", "high", "low", "close", "volume", "ts"]
        ]
        for step in session["steps"]:
            ts = step["ts"]
            queue.extend(step["reads"])
            signal = runtime.step(ts, bars.loc[bars.ts <= ts])
            if queue:
                raise ValueError(f"Unused reads at {ts}")
            if signal:
                output.append(dict(ts=ts, side=signal))
    return output
