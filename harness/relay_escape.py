"""Bounded alternatives for the exact worker; never published as front points."""

from collections import deque


class Alternatives:
    def __init__(self, cfg, native):
        self.key = native.key
        self.items = deque(maxlen=cfg["capacity"])
        self.threshold = cfg["stagnation"]
        self.probability = cfg["resume_probability"]
        self.slack = cfg["depth_slack"]
        self.misses = 0

    @property
    def ready(self):
        return self.misses >= self.threshold

    def restart(self, default, rng, stats):
        # Each restart is eligible until the next insertion, not just the first.
        if self.items and self.ready and rng.random() < self.probability:
            stats["resumed"] += 1
            # Keep the original allowance across restarts, not an ever-growing
            # allowance relative to the latest off-front circuit.
            return rng.choice(self.items)[1]
        return default, default[1], default[2]

    def remember(self, trial, anchor, depth, stats):
        key = self.key(trial[0])
        if not any(k == key for k, _ in self.items):
            self.items.append((key, (trial, anchor, depth)))
            stats["stored"] += 1
