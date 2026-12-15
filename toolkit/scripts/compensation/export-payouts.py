#!/usr/bin/env python3
"""Export a complete quarter's payments from a compute-quarter.py result folder, for payment and review.

Writes to --out:
  q<N>-payouts.csv        one row per address paid: the payment (rounded down to the cent), the
                          exact amount, its governor and delegator parts, and the vault counts
  q<N>-below-minimum.csv  the addresses whose total is under the 1 USDT minimum (not paid)
  q<N>-breakdown.csv      every governor fee and delegator amount by vault, which add up to the
                          totals per address; `governed_by` is the governor that earned a fee
                          paid to another address (see compute-quarter.py --governor-payees)
  totals.json             the sums that reconcile the files with the quarter's budget
  SHA256SUMS

Addresses are EIP-55 checksummed. With --check-code, an `address_type` column reads each
address's code at the snapshot's Ethereum block (paid Alchemy RPC: ETH_RPC_URL, or RPC_URL in
airdrop/.env): `wallet` (no code), `wallet (EIP-7702)` (an account delegating to code, still
controlled by its key), `Safe` (answers getThreshold() and getOwners()), or `contract`
(anything else: check that it can move USDT before paying it). The export refuses a quarter
that has not ended.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import os
import sys
from collections import defaultdict
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE.parent / "contract-review"))
import contract_review_lib as crl  # noqa: E402

CENT = Decimal("0.01")
MINIMUM = Decimal(1)
QUARTER_USDT = Decimal(343_000)


def rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write(path: Path, header: list[str], body: list[list]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(body)


def address_types(addresses: list[str], block: int, env: Path) -> dict[str, str]:
    spec = importlib.util.spec_from_file_location("collect", HERE / "collect-vault-state.py")
    collect = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(collect)
    url = os.environ.get("ETH_RPC_URL") or collect.env_value(env, "RPC_URL")
    if not url:
        raise SystemExit(f"set ETH_RPC_URL or RPC_URL in {env}")
    rpc = collect.bl.Rpc(url, "ethereum", batch_size=50, workers=6)
    tag = hex(block)
    codes = collect.calls_ok(rpc, [("eth_getCode", [a, tag]) for a in addresses], "code")
    out = {a: "wallet" for a, code in zip(addresses, codes) if not code or code == "0x"}
    out.update({a: "wallet (EIP-7702)" for a, code in zip(addresses, codes) if code and code.startswith("0xef0100") and len(code) == 48})
    rest = [a for a in addresses if a not in out]
    calls = [("eth_call", [{"to": a, "data": crl.selector(sig)}, tag]) for a in rest for sig in ("getThreshold()", "getOwners()")]
    answers = collect.calls_ok(rpc, calls, "Safe getters", reverts_as="0x")
    for i, a in enumerate(rest):
        threshold, owners = answers[2 * i:2 * i + 2]
        safe = len(threshold) == 66 and int(threshold, 16) > 0 and len(owners) > 130
        out[a] = "Safe" if safe else "contract"
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", required=True, type=Path, help="compute-quarter.py output of a complete quarter")
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--check-code", action="store_true", help="mark addresses with contract code (needs the RPC)")
    p.add_argument("--env", type=Path, default=REPO / "airdrop" / ".env")
    args = p.parse_args()

    summary = json.loads((args.results / "summary.json").read_text(encoding="utf-8"))
    if not summary["status"].startswith("complete quarter"):
        raise SystemExit(f"the quarter in {args.results} has not ended: {summary['status']}")
    if summary["failed_checks"]:
        raise SystemExit(f"the run has failed checks: {summary['failed_checks']}")
    number = summary["quarter"]["number"]
    args.out.mkdir(parents=True, exist_ok=True)

    totals = rows(args.results / "payouts.csv")
    names = {r["vault"]: r["name"] for r in rows(args.results / "vaults.csv")}
    lower = sorted(r["address"] for r in totals)
    code = address_types(lower, summary["as_of"]["ethereum_block"], args.env) if args.check_code else None

    paid, below = [], []
    for r in totals:
        exact = Decimal(r["projected_total_usdt"])
        payment = exact.quantize(CENT, rounding=ROUND_DOWN)
        if payment < MINIMUM:
            payment = Decimal(0)
        line = [crl.to_checksum(r["address"]), f"{payment:.2f}", r["projected_total_usdt"], r["projected_governor_usdt"],
                r["projected_depositor_usdt"], r["vaults_as_governor"], r["vaults_as_depositor"]]
        if code is not None:
            line.append(code[r["address"]])
        if payment > 0:
            paid.append((payment, line))
        elif exact > 0:
            below.append((exact, line))
    paid.sort(key=lambda x: (-x[0], x[1][0].lower()))
    below.sort(key=lambda x: (-x[0], x[1][0].lower()))
    header = ["address", "payment_usdt", "exact_usdt", "governor_usdt", "delegator_usdt", "vaults_as_governor", "vaults_as_delegator"]
    if code is not None:
        header.append("address_type")
    write(args.out / f"q{number}-payouts.csv", header, [line for _, line in paid])
    write(args.out / f"q{number}-below-minimum.csv", header, [line for _, line in below])

    parts = []
    by_address = defaultdict(Decimal)
    for r in rows(args.results / "governors.csv"):
        if Decimal(r["projected_fee_usdt"]) > 0:
            payee = r.get("paid_to") or r["governor"]
            parts.append([crl.to_checksum(payee), "governor", crl.to_checksum(r["vault"]), r["name"], r["projected_fee_usdt"],
                          crl.to_checksum(r["governor"])])
            by_address[payee] += Decimal(r["projected_fee_usdt"])
    for r in rows(args.results / "depositors.csv"):
        if Decimal(r["projected_usdt"]) > 0:
            parts.append([crl.to_checksum(r["depositor"]), "delegator", crl.to_checksum(r["vault"]), names.get(r["vault"], r["name"]),
                          r["projected_usdt"], ""])
            by_address[r["depositor"]] += Decimal(r["projected_usdt"])
    parts.sort(key=lambda x: (x[0].lower(), x[1], x[2].lower()))
    write(args.out / f"q{number}-breakdown.csv", ["address", "role", "vault", "vault_name", "usdt", "governed_by"], parts)

    exact_total = sum((Decimal(r["projected_total_usdt"]) for r in totals), Decimal(0))
    paid_total = sum((x for x, _ in paid), Decimal(0))
    below_total = sum((x for x, _ in below), Decimal(0))
    worst = max(abs(by_address[r["address"]] - Decimal(r["projected_total_usdt"])) for r in totals)
    reconciled = {
        "quarter": summary["quarter"],
        "snapshot": {k: summary["as_of"][k] for k in ("ethereum_block", "ethereum_block_hash", "time_utc", "base_block")},
        "rule": summary["rule"],
        "governor_payees": summary.get("governor_payees"),
        "addresses_paid": len(paid),
        "paid_usdt": f"{paid_total:.2f}",
        "addresses_below_minimum": len(below),
        "below_minimum_usdt": f"{below_total:.6f}",
        "rounding_usdt": f"{exact_total - below_total - paid_total:.6f}",
        "unpaid_usdt": f"{QUARTER_USDT - paid_total:.2f}",
        "sum_of_exact_amounts_usdt": f"{exact_total:.6f}",
        "breakdown_rows": len(parts),
        "largest_breakdown_difference_usdt": f"{worst:.6f}",
        "paid_by_address_type": {
            kind: {"addresses": sum(1 for _, line in paid if line[-1] == kind),
                   "usdt": f"{sum((x for x, line in paid if line[-1] == kind), Decimal(0)):.2f}"}
            for kind in ("wallet", "wallet (EIP-7702)", "Safe", "contract")
        } if code is not None else None,
    }
    (args.out / "totals.json").write_text(json.dumps(reconciled, indent=1) + "\n", encoding="utf-8")
    files = [f"q{number}-payouts.csv", f"q{number}-below-minimum.csv", f"q{number}-breakdown.csv", "totals.json"]
    sums = "".join(f"{hashlib.sha256((args.out / n).read_bytes()).hexdigest()}  {n}\n" for n in files)
    (args.out / "SHA256SUMS").write_text(sums, encoding="utf-8")
    print(json.dumps(reconciled, indent=1))


if __name__ == "__main__":
    main()
