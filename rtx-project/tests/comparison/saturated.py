"""Validate the saturated-append comparison and summarize independent boot pairs."""
import argparse
import csv
import hashlib
import json
import random
import re
from pathlib import Path
from statistics import mean, median
from uuid import UUID


def read_windows(lines, variant, iterations=32):
    hybrid = variant.startswith("v4-")
    observed = variant == "v4-sat-stats-micro"
    starts = (0, 64) if hybrid else (0, 64, 48)
    cfg, = [json.loads(line.split("RTXBENCH_CONFIG ", 1)[1])
            for line in lines if "RTXBENCH_CONFIG " in line]
    flags = tuple(cfg[k] for k in ("hybrid", "cache", "tail", "debug", "stats", "k", "iterations"))
    if cfg["mode"] != "performance" or flags != (int(hybrid), 1, 1, 0, int(observed), 16 if hybrid else -1, iterations):
        raise ValueError(f"unexpected configuration for {variant}: {flags}")
    clock, = [float(m.group(1)) for line in lines
              for m in re.finditer(r"timer\(s\) running at (\d+(?:\.\d+)?)MHz", line)]
    if clock <= 0:
        raise ValueError("invalid timer frequency")
    samples = {}
    for line in lines:
        if "RTXSAT " not in line:
            continue
        fields = dict(field.split("=") for field in line.split("RTXSAT ", 1)[1].split())
        r, n, ops, ns, promotions, err = (int(fields[k]) for k in
                                           ("round", "start", "ops", "ns", "promote", "err"))
        expected = (4096 if n == 64 else 0) if observed else -1
        if (r, n) in samples or ops != 4096 or err or promotions != expected or ns <= 0:
            raise ValueError(f"invalid {variant} batch: {line}")
        if r and not observed and ns * clock < 100 * 1000:
            raise ValueError(f"fewer than 100 timer ticks: {line}")
        samples[r, n] = ns / ops
    if samples.keys() != {(r, n) for r in range(iterations + 1) for n in starts}:
        raise ValueError(f"incomplete or unexpected batches for {variant}")
    return {n: [samples[r, n] for r in range(1, iterations + 1)] for n in starts}


def summarize(runs):
    from matrix import saturated_plan, sha
    seen_boots = set()
    images = {}
    values = {}
    for i, (pair, variant) in enumerate(saturated_plan()):
        directory = runs / f"{i:03}-{pair:02}-{variant}"
        meta = json.loads((directory / "manifest.json").read_text())
        raw = (directory / "serial.log").read_bytes()
        boot = UUID(meta["boot_id"])
        if ((meta["repeat"], meta["variant"]) != (pair, variant) or boot in seen_boots or
                hashlib.sha256(raw).hexdigest() != meta["serial_sha256"]):
            raise ValueError(f"boot identity or log mismatch: {directory}")
        seen_boots.add(boot)
        if variant not in images:
            images[variant] = sha(runs.parent / "builds" / variant / "Image")
        if images[variant] != meta["image_sha256"] or sha(directory / "results.tar.gz") != meta["archive_sha256"]:
            raise ValueError(f"image or guest archive mismatch: {directory}")
        values[pair, variant] = read_windows(raw.decode().splitlines(), variant)
    for condition, rb, hybrid in (("empty", 0, 0), ("full", 64, 64), ("tree_matched", 48, 64)):
        for func in (median, mean):
            changes, ratios = [], []
            for pair in range(1, 41):
                v3 = func(values[pair, "v3-sat-micro"][rb])
                v4 = func(values[pair, "v4-sat-micro"][hybrid])
                changes.append(v4 - v3)
                ratios.append(100 * (v4 / v3 - 1))
            for unit, data in (("ns/append", changes), ("percent", ratios)):
                rng = random.Random(16)
                ci = sorted(median(rng.choices(data, k=40)) for _ in range(10000))
                yield condition, func.__name__, unit, median(data), ci[249], ci[9749]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rows = list(summarize(args.runs))
    with args.output.open("x", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("condition", "within_boot", "unit", "paired_median", "ci_low", "ci_high"))
        writer.writerows(rows)
