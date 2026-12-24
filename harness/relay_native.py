"""Checked ctypes boundary. All buffers belong to the calling Python worker."""

import ctypes as C
import time


class Native:
    def __init__(self, path):
        # CDLL releases the GIL through decoding, simulation, search and encoding.
        self.lib = C.CDLL(str(path))
        graph = [C.c_char_p, C.c_size_t]
        words = C.POINTER(C.c_uint64)
        self.lib.structure_key.argtypes = graph
        self.lib.structure_key.restype = C.c_uint64
        self.lib.search_v3.argtypes = graph + [C.POINTER(C.c_int), C.c_uint32, C.c_double,
                                            words, C.POINTER(C.c_char), C.c_size_t]
        self.lib.probe.argtypes = graph + [C.c_int]*5 + [words, C.c_size_t]

    def key(self, graph):
        return self.lib.structure_key(graph, len(graph))

    def step(self, graph, cfg, rng, deadline, stats, joint, explore=True):
        wide = cfg.get("shared_window") if joint and explore else None
        if wide and rng.random() >= wide["probability"]:
            wide = None
        limits = (C.c_int * 9)(cfg["targets"], cfg["divisors"], cfg["outer_literals"],
                              cfg["joint_windows"] if joint else 0, cfg["joint_literals"] if joint else 0,
                              wide["windows"] if wide else 0, wide["sides"] if wide else 0,
                              cfg["alternatives"]["depth_slack"] if wide and "alternatives" in cfg else 0,
                              wide["gain_checks"] if wide else 0)
        result = (C.c_uint64 * 11)()
        # Each gate uses 2–6 bytes; 3x plus slack covers four extra gates.
        # AIGER allows 256 output lines
        # and each new output literal fits in six digits plus newline.
        output = C.create_string_buffer(3 * len(graph) + 256 * 7 + 128)
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            return None
        size = self.lib.search_v3(graph, len(graph), limits, rng.getrandbits(cfg["seed_bits"]),
                               seconds, result, output, len(output))
        if size < 0:
            raise RuntimeError("native search failed")
        targets, pairs, windows, original, dual, literal, area, depth, tested, constraints, added = result
        stats.update(targets=targets, pairs=pairs, windows=windows, wide_tests=tested, constraints=constraints)
        if not size:
            return None
        if added:
            stats[f"wide_{added}"] += 1
            op = "wide_shrink" if area < original else "wide_neutral" if area == original else "wide_grow"
        elif dual:
            op = "joint_shrink" if area < original else "joint_neutral"
        elif literal:
            op = "delete"
        else:
            op = "shrink" if area < original else "neutral" if area == original else "grow"
        return (output[:size], area, depth), op
