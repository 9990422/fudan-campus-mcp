"""One-shot timing comparison for a dedicated local MCP tunnel. No request data."""
import argparse
from http.client import HTTPConnection, HTTPException
import math
import re
import time

PREFIX = "command_end_to_end_latency_milliseconds_"
METHODS = ("initialize", "notifications/initialized", "server/discover", "tools/list", "tools/call")
PHASES = ("enqueue_to_response", "poll_to_response")


def snapshot(metrics):
    start = None
    counters = {}
    for line in metrics.splitlines():
        if line.startswith(("process_start_time_seconds ", "process_start_time_seconds{")):
            start = float(line.rsplit(" ", 1)[-1])
        if not line.startswith((PREFIX + "sum{", PREFIX + "count{")):
            continue
        labels, value = line.rsplit(" ", 1)
        tags = dict(re.findall(r'(?:\{|,)(request_method|latency_type)="([^"]*)"', labels))
        method, phase = tags.get("request_method"), tags.get("latency_type")
        if method not in METHODS or phase not in PHASES:
            continue
        field = labels.split("{", 1)[0][len(PREFIX):]
        value = float(value)
        if not math.isfinite(value) or value < 0 or (field == "count" and not value.is_integer()):
            raise ValueError("Invalid timing counter")
        key = method, phase, field
        counters[key] = counters.get(key, 0) + value
    if not start or not math.isfinite(start) or start < 0:
        raise ValueError("Missing process start time")
    for method, _, _ in counters:
        if any((method, phase, field) not in counters for phase in PHASES for field in ("count", "sum")):
            raise ValueError("Incomplete timing snapshot")
    return start, counters


def compare(before, after):
    start, previous = before
    new_start, current = after
    if start != new_start or not previous.keys() <= current.keys():
        raise ValueError("Tunnel restarted or metrics changed")
    delta = {k: v - previous.get(k, 0) for k, v in current.items()}
    if any(v < 0 for v in delta.values()):
        raise ValueError("Timing counter reset")
    rows = []
    for method in METHODS:
        totals, processing = PHASES
        n = delta.get((method, totals, "count"), 0)
        done = delta.get((method, processing, "count"), 0)
        total = delta.get((method, totals, "sum"), 0)
        elapsed = delta.get((method, processing, "sum"), 0)
        if n != done or elapsed > total or (not n and total):
            raise ValueError("Mismatched phase measurements, retry in a quiet window")
        if n:
            rows.append((method, int(n), (total - elapsed) / n, elapsed / n, total / n))
    return rows


def sample():
    connection = HTTPConnection("127.0.0.1", 8080, timeout=3)
    try:
        connection.request("GET", "/metrics")
        response = connection.getresponse()
        data = response.read(2_000_001)
        if response.status != 200 or len(data) > 2_000_000:
            raise ValueError("Unexpected metrics response")
        return snapshot(data.decode("utf-8"))
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=20)
    seconds = parser.parse_args().seconds
    if not 1 <= seconds <= 120:
        parser.error("Choose a window between 1 and 120 seconds.")
    try:
        before = sample()
        print("Window open. Run a read-only connector query now.", flush=True)
        time.sleep(seconds)
        rows = compare(before, sample())
    except (ValueError, HTTPException, OSError):
        raise SystemExit("Invalid or interrupted tunnel measurement. Check the local listener and retry.") from None
    if not rows:
        raise SystemExit("No completed MCP calls in this window.")
    print("method calls mean_wait_ms mean_processing_and_delivery_ms mean_total_ms")
    for method, count, wait, processing, total in rows:
        print(f"{method} {count} {wait:.1f} {processing:.1f} {total:.1f}")


if __name__ == "__main__":
    main()
