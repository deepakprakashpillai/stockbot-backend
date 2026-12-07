"""Run the live worker with an external reducer watchdog."""

import argparse
import json
import os
import signal
import sys
from threading import Event
from types import FrameType

from app.infrastructure.live.watchdog import supervise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", action="store_true")
    parser.add_argument("--hold", action="store_true")
    args = parser.parse_args()
    if args.hold and not args.fixture:
        parser.error("--hold requires --fixture")
    stop = Event()

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    command = [sys.executable, "-m", "app.live_runtime"]
    if args.fixture:
        command.append("--fixture")
    if args.hold:
        command.append("--hold")
    # Expanded evaluations include database work; a deployment may allow a longer
    # bound than the 1-second default before fencing the reducer as hung.
    hard = float(os.environ.get("STOCKBOT_REDUCER_HARD_SECONDS", "1.0"))
    if not 0 < hard <= 120:
        parser.error("STOCKBOT_REDUCER_HARD_SECONDS must be between 0 and 120")
    # A killed child can still own its lease until expiry. Wait once, then recover
    # through the normal fenced startup, which leaves interrupted trials paused.
    code, reason = supervise(command, stop=stop, hard_seconds=hard)
    if reason is not None:
        print(json.dumps({"watchdog": reason}), flush=True)
    if reason in {"REDUCER_TIMEOUT", "HEARTBEAT_TIMEOUT"} and not stop.wait(5.5):
        code, reason = supervise(command, stop=stop, hard_seconds=hard)
        if reason is not None:
            print(json.dumps({"watchdog": reason}), flush=True)
    return 0 if code == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
