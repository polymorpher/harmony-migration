#!/usr/bin/env python3
"""safe-batch build and verify for a token with other than 18 decimals (USDT has 6)."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import safe_batch  # noqa: E402

SAFE = "0xf868743BE6bbdA38929C03616234684E6D3Ded20"
USDT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
ONE = "0xFf74317E948695297acb79Cb2De06111F5Cc16b3"
ROWS = [("0x0529ea5885702715e83923c59746ae8734c553B7", "40546.86"),
        ("0x41134365d5e0047C65D488D1177FD655eb7BDd78", "370.08"),
        ("0x947fBa42F5a8ca5E1e2eBDE753aC1a1B18e040aC", "1.01")]


class DecimalsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.env = self.tmp / "empty.env"
        self.env.write_text("", encoding="utf-8")
        self.input = self.tmp / "payouts.csv"
        with self.input.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["address", "payment_usdt"])
            w.writerows(ROWS)

    def build(self, out: Path, token: str, decimals: int, *extra: str) -> None:
        argv = ["build", "--input", str(self.input), "--out-dir", str(out), "--safe", SAFE, "--token", token,
                "--safe-version", "1.4.1", "--chain-id", "1", "--nonce", "68", "--env", str(self.env),
                "--amount-column", "payment_usdt", "--amount-unit", "one", "--decimals", str(decimals), *extra]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            safe_batch.main(argv)

    def test_usdt_amounts_are_in_its_smallest_unit(self) -> None:
        out = self.tmp / "usdt"
        self.build(out, USDT, 6, "--expect-total", "40917.95", "--expect-count", "3")
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["token_decimals"], 6)
        self.assertEqual(manifest["total_amount"], "40917950000")
        self.assertEqual(manifest["total_amount_display"], "40,917.95")
        with (out / "recipients.csv").open(encoding="utf-8") as f:
            recipients = list(csv.DictReader(f))
        self.assertEqual([r["amount_smallest_unit"] for r in recipients], ["40546860000", "370080000", "1010000"])
        self.assertEqual([r["amount_tokens"] for r in recipients], ["40546.86", "370.08", "1.01"])
        record = json.loads((out / manifest["transactions"][0]["folder"] / "safe-transaction.json").read_text(encoding="utf-8"))
        _, transfers = safe_batch.describe_calls(record["to"], common.unhex(record["data"]), int(record["operation"]))
        self.assertEqual([(t, a) for _, t, a in transfers], [(common.to_checksum(r), int(round(float(v) * 10**6))) for r, v in ROWS])
        self.assertIn("Token decimals: 6", (out / "SIGNING-SHEET.md").read_text(encoding="utf-8"))
        checks = safe_batch.Checks()
        safe_batch.verify_offline(out, checks)
        self.assertEqual(checks.failures, [])

    def test_one_keeps_its_formats(self) -> None:
        out = self.tmp / "one"
        self.build(out, ONE, 18)
        with (out / "recipients.csv").open(encoding="utf-8") as f:
            header = next(csv.reader(f))
        self.assertEqual(header, ["address", "amount_atto", "amount_tokens"])
        self.assertNotIn("Token decimals", (out / "SIGNING-SHEET.md").read_text(encoding="utf-8"))
        checks = safe_batch.Checks()
        safe_batch.verify_offline(out, checks)
        self.assertEqual(checks.failures, [])

    def test_too_many_decimal_places_is_refused(self) -> None:
        with self.input.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["0x5c57932Bdf3bf10AE7Eb0517e71378339D85e8C6", "1.0000001"])
        with self.assertRaises(SystemExit):
            self.build(self.tmp / "bad", USDT, 6)

    def test_verify_catches_an_edited_amount(self) -> None:
        out = self.tmp / "usdt"
        self.build(out, USDT, 6)
        path = out / "recipients.csv"
        path.write_text(path.read_text(encoding="utf-8").replace("370080000", "370090000"), encoding="utf-8")
        checks = safe_batch.Checks()
        safe_batch.verify_offline(out, checks)
        self.assertTrue(checks.failures)


if __name__ == "__main__":
    unittest.main()
