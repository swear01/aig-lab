"""Fresh development blocks and paired controls for the sealed Astra study."""

from harness import research_compare


def configure(base, stream, duration):
    for key in ("iterations", "development_per_round", "evaluation_per_round", "final_cases", "max_slot_seconds"):
        value = stream.get(key)
        if type(value) is not int or value <= 0:
            raise ValueError("invalid stream size or budget")
    if not isinstance(stream.get("line"), str) or not stream["line"].strip():
        raise ValueError("missing stream identity")
    n = stream["iterations"]
    dev = n * stream["development_per_round"]
    held = n * stream["evaluation_per_round"] + stream["final_cases"]
    seconds = base["outer_seconds"] * n + duration * (dev + 2 * held)
    if base["repeats"] != 1 or seconds > stream["max_slot_seconds"]:
        raise ValueError("stream requires single attempts within registered budget")
    return dict(base, stream=stream, line=stream["line"], iterations=n, development_cases=dev,
                heldout_cases=held, heldout_families=held, stop="planned-iterations-or-infrastructure-error",
                schedule=["development", "outer", "paired-evaluation", "final-pair"])


def partitions(index, plan):
    """Persist ordered lists explicitly since registration hashes sort object keys."""
    stream = plan["stream"]
    dev, held = index["development"], index["heldout"]
    if len(dev) != plan["development_cases"] or len(held) != plan["heldout_cases"]:
        raise ValueError("stream partition size mismatch")
    if any(row["exposure"] == "known" for row in dev.values()):
        raise ValueError("previously exposed stream task")
    if len({row["family"].casefold() for row in held.values()}) != len(held):
        raise ValueError("stream evaluation and final families must be distinct")
    d, e = stream["development_per_round"], stream["evaluation_per_round"]
    dev, held = list(dev), list(held)
    rounds = [dict(development=dev[i*d:(i+1)*d], evaluation=held[i*e:(i+1)*e])
              for i in range(plan["iterations"])]
    return dict(rounds=rounds, final=held[-stream["final_cases"]:])


def _pair(origin, current, panel, order, reverse):
    if origin == current:
        return
    arms = [("origin", origin), ("current", current)]
    if reverse:
        arms.reverse()
    for arm, snapshot in arms:
        yield dict(name=f"{panel}-{arm}", snapshot=snapshot, split="heldout", repeat=0,
                   role="inner", panel=panel, arm=arm, order=order)


def schedule(reg, history):
    origin = current = eligible = reg["start"]
    human = False
    for i, block in enumerate(reg["panels"]["rounds"]):
        common = dict(snapshot=current, split="development", order=block["development"])
        yield dict(common, name=f"r{i}-development", repeat=0, role="inner")
        yield dict(common, name=f"r{i}-outer", repeat=None, role="outer")
        if i >= len(history["reviews"]):
            return
        decision = history["reviews"][i]
        if decision["parent"] != current:
            raise ValueError("broken stream lineage")
        if decision["action"] == "infrastructure_error":
            return
        current = decision["snapshot"]
        human |= decision["human_solution"]
        if not human:
            eligible = current
        yield from _pair(origin, current, f"r{i}", block["evaluation"], i % 2)
    yield from _pair(origin, eligible, "final", reg["panels"]["final"], len(history["reviews"]) % 2)


def comparisons(stages, groups, excluded):
    """Pair only identical, preassigned questions within each sealed panel."""
    panels = {}
    for record in stages:
        stage = record["stage"]
        if stage["split"] == "heldout":
            panels.setdefault(stage["panel"], {})[stage["arm"]] = stage
    comparisons = {}
    for name, arms in panels.items():
        if set(arms) != {"origin", "current"} or arms["origin"]["order"] != arms["current"]["order"]:
            raise ValueError("incomplete stream panel")
        rows = []
        for arm in ("origin", "current"):
            stage = arms[arm]
            keys = set(stage["order"])
            samples = [r for r in groups[stage["snapshot"]] if r["case"] in keys]
            if {r["case"] for r in samples} != keys or len(samples) != len(keys):
                raise ValueError("incomplete stream panel")
            rows.append(samples)
        comparisons[name] = research_compare.compare(*rows, excluded)
    return comparisons.pop("final", None), comparisons
