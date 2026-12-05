"""Evaluate independent runtime progress against an external deadline."""

from dataclasses import dataclass


@dataclass(slots=True)
class Watchdog:
    reducer_hard_seconds: float = 1.0
    heartbeat_hard_seconds: float = 6.0
    reducer_started: float | None = None
    last_heartbeat: float | None = None
    last_journal: float | None = None
    last_evaluation: float | None = None
    slow_reducers: int = 0

    def observe(self, event: str, at: float) -> None:
        if event == "heartbeat":
            self.last_heartbeat = at
        elif event == "journal":
            self.last_journal = at
        elif event == "reduce-start":
            self.reducer_started = at
        elif event == "reduce-end":
            if self.reducer_started is not None and at - self.reducer_started > 0.01:
                self.slow_reducers += 1
            self.reducer_started = None
            self.last_evaluation = at

    def reason(self, now: float) -> str | None:
        if (
            self.reducer_started is not None
            and now - self.reducer_started >= self.reducer_hard_seconds
        ):
            return "REDUCER_TIMEOUT"
        if (
            self.last_heartbeat is not None
            and now - self.last_heartbeat >= self.heartbeat_hard_seconds
        ):
            return "HEARTBEAT_TIMEOUT"
        return None
