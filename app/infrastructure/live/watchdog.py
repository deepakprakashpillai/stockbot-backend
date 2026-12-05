"""A process supervisor that can fence a hung worker by stopping its process."""

import os
import select
import signal
import subprocess
import time
from collections.abc import Sequence

from app.application.live.watchdog import Watchdog


def notify(event: str) -> None:
    fd = os.environ.get("STOCKBOT_WATCHDOG_FD")
    if fd is not None:
        os.write(int(fd), f"{event} {time.monotonic()}\n".encode())


def supervise(
    command: Sequence[str], *, stop: object, hard_seconds: float = 1.0
) -> tuple[int, str | None]:
    """Run and reap one child, measuring reducer activity independently of its loop."""
    from threading import Event

    if not isinstance(stop, Event):
        raise TypeError("Supervisor requires a stop event")
    read_fd, write_fd = os.pipe()
    try:
        child = subprocess.Popen(
            command, pass_fds=(write_fd,), env=os.environ | {"STOCKBOT_WATCHDOG_FD": str(write_fd)}
        )
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    watchdog = Watchdog(hard_seconds)
    watchdog.observe("heartbeat", time.monotonic())
    pending = b""
    shutdown_at = None
    reason = None
    try:
        while child.poll() is None:
            now = time.monotonic()
            if stop.is_set() and shutdown_at is None:
                child.send_signal(signal.SIGTERM)
                shutdown_at = now + 10
            ready, _, _ = select.select([read_fd], [], [], 0.05)
            if ready:
                pending += os.read(read_fd, 4096)
                lines = pending.split(b"\n")
                pending = lines.pop()
                for line in lines:
                    try:
                        name, stamp = line.decode().split(" ")
                        watchdog.observe(name, float(stamp))
                    except ValueError:
                        continue
                if len(pending) > 256:
                    pending = b""
            now = time.monotonic()
            reason = (
                "SHUTDOWN_TIMEOUT"
                if shutdown_at is not None and now >= shutdown_at
                else watchdog.reason(now)
                if shutdown_at is None
                else None
            )
            if reason is not None:
                child.kill()
                break
        return child.wait(timeout=5), reason
    finally:
        os.close(read_fd)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
