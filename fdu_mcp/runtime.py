"""On-demand resource controls. No worker, timer or host-wide process operations."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import os
from pathlib import Path
from time import monotonic

from . import parsers

LOW_MIB = 240
CRITICAL_MIB = 160
managed = ContextVar("mcp_managed", default=False)
elearning_fast = ContextVar("elearning_fast", default=None)


def available_mib():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def low():
    n = available_mib()
    return n is not None and n < LOW_MIB


def allow_launch():
    if managed.get():
        n = available_mib()
        if n is not None and n < CRITICAL_MIB:
            raise parsers.SourceError("request_failed", "服务器可用内存不足，未启动浏览器。请稍后再查。")


@asynccontextmanager
async def slot(root, group, count=1):
    """Use fixed local OS locks; process exit automatically releases each lease."""
    if os.name != "posix" or not root.is_dir():
        yield
        return
    import fcntl
    guard = None
    try:
        while guard is None:
            for i in range(count):
                candidate = (root / f"{group}-{i}.lock").open("a+b")
                try:
                    fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    candidate.close()
                except BaseException:
                    candidate.close()
                    raise
                else:
                    guard = candidate
                    break
            if guard is None:
                await asyncio.sleep(.075)
        yield
    finally:
        if guard is not None:
            guard.close()


class Backoff:
    """Only repeated transient read failures of the same tool count."""
    def __init__(self):
        self.state = {}

    def blocked(self, name):
        return self.state.get(name, (0, 0))[1] > monotonic()

    def observe(self, name, status):
        if status != "request_failed":
            self.state.pop(name, None)
            return
        count, until = self.state.get(name, (0, 0))
        count = 1 if until else count + 1
        self.state[name] = (count, monotonic() + 20 if count >= 3 else 0)
