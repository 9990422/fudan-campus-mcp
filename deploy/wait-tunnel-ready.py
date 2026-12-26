"""One-shot release check. No credentials, public listeners, proxy or redirects."""
from http.client import HTTPConnection, HTTPException
import math
import time


def read(path):
    conn = HTTPConnection("127.0.0.1", 8080, timeout=2)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            return ""
        return response.read(2_000_000).decode("utf-8", "replace") or "ok"
    finally:
        conn.close()


def recent_poll(metrics, now):
    for line in metrics.splitlines():
        key = line.split("{", 1)[0].split(" ", 1)[0]
        if key == "commands_poll_last_successful_timestamp_seconds":
            try:
                ts = float(line.rsplit(" ", 1)[1])
            except (ValueError, IndexError):
                continue
            if math.isfinite(ts) and 0 <= now - ts <= 60:
                return True
    return False


def main():
    start = time.monotonic()
    ready = False
    while time.monotonic() - start < 75:
        try:
            if read("/readyz"):
                if not ready:
                    print(f"readyz after {time.monotonic()-start:.1f}s", flush=True)
                    ready = True
                if recent_poll(read("/metrics"), time.time()):
                    print(f"poll confirmed after {time.monotonic()-start:.1f}s", flush=True)
                    return
        except (HTTPException, OSError):
            pass
        time.sleep(1)
    raise SystemExit("Tunnel readiness or a recent successful poll was not confirmed.")


if __name__ == "__main__":
    main()
