"""The city's clock. It never waits, so the agent has to know what time it is there."""
import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta


LAST_MINUTES = 4
CLOSING_SECONDS = 20
LAST_CALL_SECONDS = 15  # closing a case takes this long: two texts and one request
# With a confirmation under way the right outcome is worth more than the nicer text, and a plain text is always ready.
LAST_CALL_CONFIRMING_SECONDS = 8


def parse(at: str) -> datetime:
    return datetime.fromisoformat(at)


@dataclass(frozen=True)
class CityClock:
    starts_at: datetime
    ends_at: datetime
    seconds_per_minute: float
    started_real: float  # time.time() when the run started

    def now(self) -> datetime:
        minutes = (time.time() - self.started_real) / self.seconds_per_minute
        return self.starts_at + timedelta(minutes=minutes)

    def real_seconds(self, minutes: float) -> float:
        return max(0.0, minutes * self.seconds_per_minute)

    def minutes_until(self, at: datetime) -> float:
        return (at - self.now()).total_seconds() / 60

    def minutes_left(self) -> float:
        return self.minutes_until(self.ends_at)

    def closing_time(self) -> bool:
        """Confirming a freeze takes 3 city minutes, so after this no freeze can change any more.

        At a fast test speed the margin is longer, because writing the closing texts takes real seconds.
        """
        return self.minutes_left() <= max(LAST_MINUTES, CLOSING_SECONDS / self.seconds_per_minute)

    def last_call(self, before: float = 0, seconds: float = LAST_CALL_SECONDS) -> bool:
        """Nothing is worth waiting for any more, if it still needs `before` city minutes."""
        return self.minutes_left() <= before + seconds / self.seconds_per_minute

    async def sleep(self, minutes: float) -> None:
        await asyncio.sleep(self.real_seconds(minutes))
