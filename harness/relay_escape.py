"""Bounded alternatives for the exact worker; never published as front points."""

from collections import deque


class Alternatives:
    def __init__(self, cfg):
        self.items = deque(maxlen=cfg["capacity"])
        self.threshold = cfg["stagnation"]
        self.probability = cfg["resume_probability"]
        self.slack = cfg["depth_slack"]
        self.misses = 0

    def restart(self, default, rng, stats):
        if self.items and self.misses >= self.threshold and rng.random() < self.probability:
            stats["resumed"] += 1
            # Keep the original allowance across restarts, not an ever-growing
            # allowance relative to the latest off-front circuit.
            return rng.choice(self.items)
        return default, default[1], default[2]

    def remember(self, trial, anchor, depth, stats):
        if not any(item[0][0] == trial[0] for item in self.items):
            self.items.append((trial, anchor, depth))
            stats["stored"] += 1
