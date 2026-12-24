import time
from dataclasses import dataclass, field


@dataclass
class CircuitBreaker:
    name: str
    failure_threshold: int = 3
    half_open_after: float = 10.0
    failures: int = 0
    successes: int = 0
    state: str = "closed"  # closed | open | half_open
    opened_at: float = field(default=0.0)

    def allow(self) -> bool:
        if self.state == "open":
            if time.monotonic() - self.opened_at >= self.half_open_after:
                self.state = "half_open"
                return True
            return False
        return True

    def record_success(self) -> None:
        self.successes += 1
        self.failures = 0
        self.state = "closed"

    def record_failure(self) -> None:
        self.failures += 1
        if self.state == "half_open" or self.failures >= self.failure_threshold:
            self.state = "open"
            self.opened_at = time.monotonic()

    def reset(self) -> None:
        self.failures = 0
        self.successes = 0
        self.state = "closed"
        self.opened_at = 0.0

    @property
    def gauge_value(self) -> int:
        return {"closed": 0, "open": 1, "half_open": 2}[self.state]
