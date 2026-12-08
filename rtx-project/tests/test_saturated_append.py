"""Reject invalid performance or path evidence before comparing append costs."""
import json
from tempfile import TemporaryDirectory
from uuid import UUID
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parent / "comparison"))
from matrix import saturated_plan, sha
from saturated import read_windows, summarize


class SaturatedAppendTest(unittest.TestCase):
    def records(self, stats):
        cfg = dict(hybrid=1, cache=1, tail=1, debug=0, stats=int(stats), k=16, iterations=1,
                   mode="performance")
        lines = ["timer(s) running at 24.00MHz", "RTXBENCH_CONFIG " + json.dumps(cfg)]
        for r in (0, 1):
            for n in (0, 64):
                promote = (4096 if n else 0) if stats else -1
                lines.append(f"RTXSAT round={r} start={n} ops=4096 ns=8192 promote={promote} err=0")
        return lines

    def test_warmup_excluded(self):
        rows = self.records(False)
        rows[2] = rows[2].replace("8192", "20480")
        self.assertEqual(read_windows(rows, "v4-sat-micro", 1), {0: [2], 64: [2]})

    def test_paired_report_and_corrupt_log(self):
        # A synthetic matrix with an exact 20% increase in every matched pair.
        with TemporaryDirectory() as temp:
            root = Path(temp)
            runs = root / "runs"
            runs.mkdir()
            for i, (pair, variant) in enumerate(saturated_plan()):
                hybrid = variant.startswith("v4-")
                stats = "stats" in variant
                cfg = dict(hybrid=int(hybrid), cache=1, tail=1, debug=0,
                           stats=int(stats), k=16 if hybrid else -1, iterations=32,
                           mode="performance")
                lines = ["timer(s) running at 24.00MHz", "RTXBENCH_CONFIG " + json.dumps(cfg)]
                for r in range(33):
                    for n in ((0, 64) if hybrid else (0, 64, 48)):
                        pr = (4096 if n else 0) if stats else -1
                        ns = (12 if hybrid else 10) * 4096
                        lines.append(f"RTXSAT round={r} start={n} ops=4096 ns={ns} promote={pr} err=0")
                d = runs / f"{i:03}-{pair:02}-{variant}"
                d.mkdir()
                image = root / "builds" / variant / "Image"
                image.parent.mkdir(parents=True, exist_ok=True)
                image.write_text(variant)
                (d / "serial.log").write_text("\n".join(lines))
                archive = d / "results.tar.gz"
                archive.write_bytes(b"fixture")
                meta = dict(repeat=pair, variant=variant, boot_id=str(UUID(int=i+1)),
                            serial_sha256=sha(d / "serial.log"), image_sha256=sha(image),
                            archive_sha256=sha(archive))
                (d / "manifest.json").write_text(json.dumps(meta))
            rows = list(summarize(runs))
            self.assertEqual(len(rows), 12)
            for _, _, unit, estimate, low, high in rows:
                for value in (estimate, low, high):
                    self.assertAlmostEqual(value, 20 if unit == "percent" else 2)
            (d / "serial.log").write_text("changed")
            with self.assertRaisesRegex(ValueError, "log mismatch"):
                list(summarize(runs))

    def test_wrong_promotion_count(self):
        rows = self.records(True)
        rows[-1] = rows[-1].replace("promote=4096", "promote=0")
        with self.assertRaises(ValueError):
            read_windows(rows, "v4-sat-stats-micro", 1)

    def test_invalid_performance_batch(self):
        rows = self.records(False)
        for bad in (rows[:-1], rows + rows[-1:],
                    rows[:-1] + [rows[-1].replace("8192", "4166")],
                    rows[:-1] + [rows[-1].replace("ops=4096", "ops=4095")],
                    self.records(True)):
            with self.subTest(tail=bad[-1]), self.assertRaises(ValueError):
                read_windows(bad, "v4-sat-micro", 1)


if __name__ == "__main__":
    unittest.main()
