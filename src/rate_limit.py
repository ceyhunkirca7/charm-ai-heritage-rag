"""
rate_limit.py — in-memory sliding-window limits (sign-in attempts, sign-ups, guest sessions)

The counts live in memory, so they start from zero when the app restarts. That is enough
for a single server process; several processes or servers would need a shared store
such as Redis.
"""
import math
import time
import threading
from collections import deque

# Above this many keys, keys whose events have all expired are dropped
_MAX_KEYS = 10_000


class SlidingWindowLimiter:
    """Allows at most `limit` events per `window` seconds for each key (for example an IP address)."""

    def __init__(self, limit, window, clock=time.time):
        self.limit = limit
        self.window = window
        self.clock = clock
        self._events = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        """Events of key still inside the window; drops the key when none are left."""
        events = self._events.get(key)
        if events is None:
            return None
        while events and events[0] <= now - self.window:
            events.popleft()
        if not events:
            del self._events[key]
            return None
        return events

    def retry_after(self, key):
        """Seconds until key may have another event; 0 when it may have one now."""
        now = self.clock()
        with self._lock:
            events = self._recent(key, now)
            if events is None or len(events) < self.limit:
                return 0
            return max(1, math.ceil(events[0] + self.window - now))

    def hit(self, key):
        """Records one event for key."""
        now = self.clock()
        with self._lock:
            self._recent(key, now)
            # maxlen keeps memory bounded even if hit() is called while the key is blocked
            self._events.setdefault(key, deque(maxlen=self.limit)).append(now)
            if len(self._events) > _MAX_KEYS:
                for other in list(self._events):
                    self._recent(other, now)

    def reset(self, key):
        """Forgets the events of key (for example after a successful sign-in)."""
        with self._lock:
            self._events.pop(key, None)
