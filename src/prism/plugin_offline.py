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


def sessions(stream):
    """Read one object at a time from an evidence JSON array."""
    decoder = json.JSONDecoder()
    buffer = ""
    end = False
    chunk_size = 65536

    def extend(size=65536):
        nonlocal buffer, end
        chunk = stream.read(size)
        end = not chunk
        buffer += chunk

    def next_token():
        nonlocal buffer
        while not end and not buffer.strip():
            buffer = ""
            extend()
        buffer = buffer.lstrip()
        return buffer[:1]

    if next_token() != "[":
        raise ValueError("Expected a tape array")
    buffer = buffer[1:]
    if next_token() == "]":
        if buffer[1:].strip():
            raise ValueError("Unexpected data after tape")
        while extra := stream.read(65536):
            if extra.strip():
                raise ValueError("Unexpected data after tape")
        return
    while next_token():
        if not buffer.startswith("{"):
            raise ValueError("Expected a tape session")
        read_size = chunk_size
        while True:
            try:
                value, consumed = decoder.raw_decode(buffer)
                break
            except json.JSONDecodeError:
                if end:
                    raise
                extend(read_size)
                read_size = min(read_size * 2, 4 * 1024 * 1024)
        yield value
        buffer = buffer[consumed:]
        token = next_token()
        if token == "]":
            if buffer[1:].strip():
                raise ValueError("Unexpected data after tape")
            while extra := stream.read(65536):
                if extra.strip():
                    raise ValueError("Unexpected data after tape")
            return
        if token != ",":
            raise ValueError("Expected another tape session")
        buffer = buffer[1:]
    raise ValueError("Truncated tape")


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
