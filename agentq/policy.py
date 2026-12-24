"""Admission decisions. Pure functions over a snapshot, so every rule can be tested without containers.

A lease covers a whole task container, because the freezer and the memory limit do too.
The light lane's growth is reserved in full, so a light job never waits for RAM held by heavy work.
"""

from dataclasses import dataclass
import math

RUNNING = ("light", "heavy")
WAITING = ("wait_light", "wait_heavy")


@dataclass
class Lease:
    task: str
    state: str           # idle, wait_light, light, wait_heavy, heavy
    usage: float = 0     # MiB in use now
    base: float = 0      # MiB in use when the lease was granted
    mem: float = 0       # MiB granted, or requested while waiting
    since: float = 0     # start of the current state


def charge(lease):
    if lease.state == "heavy":
        return max(lease.usage, lease.base + lease.mem)
    # Frozen or idle containers cannot grow. Light growth is covered by the lane reserve.
    return lease.base if lease.state == "light" else lease.usage


def room(leases, capacity):
    return capacity - sum(map(charge, leases))


def queue(waits, now):
    """Queue time in seconds: the higher p95 of the two lanes, and the longest wait still open.

    waits: (lane, start, end) with end None while waiting. Lanes are apart because the many short light waits would hide
    the heavy ones.
    """
    lanes = {}
    for lane, start, end in waits:
        lanes.setdefault(lane, []).append(max(0, (now if end is None else end) - start))
    return dict(p95=max((percentile(times, 0.95) for times in lanes.values()), default=0),
                oldest=max((max(0, now - start) for _, start, end in waits if end is None), default=0))


def percentile(values, share):
    """The nearest rank, so one long wait among a few is not averaged away."""
    values = sorted(values)
    return values[max(0, math.ceil(share * len(values)) - 1)]


def heavy_slots(running, least, most, spare):
    """Slots open now. Heavy jobs often use fewer CPUs than they may, so idle CPUs admit one more job at a time."""
    return max(least, min(most, running + 1)) if spare else least


def admit(leases, now, capacity, light_slots, heavy_slots, starve):
    """Return the waiting leases that may run now, as (task, lane)."""
    left = room(leases, capacity)
    count = {lane: sum(lease.state == lane for lease in leases) for lane in RUNNING}
    out = []
    if left >= 0:
        for lease in _queue(leases, "wait_light")[:max(0, light_slots - count["light"])]:
            out.append((lease.task, "light"))
    slots = heavy_slots - count["heavy"]
    for lease in _queue(leases, "wait_heavy"):
        if slots < 1:
            break
        if lease.mem <= left:
            out.append((lease.task, "heavy"))
            left -= lease.mem
            slots -= 1
        elif now - lease.since >= starve:
            break  # Smaller jobs may pass a large one only until it has waited long enough.
    return out


def preempt(leases, now, capacity, heavy_slots, turn):
    """Pick a heavy lease that has used its turn, if pausing it lets the first waiter run."""
    waiting = _queue(leases, "wait_heavy")
    running = _queue(leases, "heavy")
    if not waiting or not running or now - running[0].since < turn:
        return None
    first, left = waiting[0], room(leases, capacity)
    if len(running) < heavy_slots and first.mem <= left:
        return None
    for victim in running:
        if now - victim.since < turn:
            break
        if first.mem <= left + charge(victim) - victim.usage:
            return victim.task
    return None


def stalled(leases):
    """Paused work can fill RAM so that nothing fits. Name the largest holder to give up.

    Work that never ran (base 0) frees nothing, so it is only the last resort.
    """
    waiting = [lease for lease in leases if lease.state in WAITING]
    if not waiting or any(lease.state in RUNNING for lease in leases):
        return None
    return max(waiting, key=lambda lease: (lease.base > 0, lease.usage)).task


def _queue(leases, state):
    return sorted((lease for lease in leases if lease.state == state), key=lambda lease: (lease.since, lease.task))
