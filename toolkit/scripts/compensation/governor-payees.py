#!/usr/bin/env python3
"""List the vaults whose governor changed after a quarter ended, so their fees go to the current governor.

For each vault with governor fees in a compute-quarter.py result folder, the governor at the
quarter's end is compared with the vault's governor() at --block (default: finalized). Where they
differ, the vault's fees earned by the quarter-end governor are paid to the current one; fees of
earlier governors in the quarter stay with them. Writes, for compute-quarter.py --governor-payees:

  governor-payees.csv   vault, name, governor_at_quarter_end, payee, fee_usdt, transfers
  governor-payees.json  the block read and its time, and the RPC host

Reads Ethereum through the paid archive RPC (ETH_RPC_URL, or RPC_URL in airdrop/.env).
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
spec = importlib.util.spec_from_file_location("collect", HERE / "collect-vault-state.py")
collect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collect)


def utc(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", required=True, type=Path, help="compute-quarter.py output of a complete quarter")
    p.add_argument("--chain", required=True, type=Path, help="the run's collect-vault-state.py output")
    p.add_argument("--out", required=True, type=Path, help="folder for governor-payees.csv and .json")
    p.add_argument("--block", default="finalized")
    p.add_argument("--env", type=Path, default=REPO / "airdrop" / ".env")
    args = p.parse_args()

    summary = json.loads((args.results / "summary.json").read_text(encoding="utf-8"))
    if not summary["status"].startswith("complete quarter"):
        raise SystemExit(f"the quarter in {args.results} has not ended")
    end = int(datetime.strptime(summary["quarter"]["end_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    snap = json.loads((args.chain / "snapshot.json").read_text(encoding="utf-8"))
    with (args.results / "governors.csv").open(encoding="utf-8") as f:
        governors = list(csv.DictReader(f))
    at_end = {r["vault"]: r for r in governors if r["current_governor"] == "True"}

    url = os.environ.get("ETH_RPC_URL") or collect.env_value(args.env, "RPC_URL")
    if not url:
        raise SystemExit(f"set ETH_RPC_URL or RPC_URL in {args.env}")
    rpc = collect.bl.Rpc(url, "ethereum", batch_size=50, workers=6)
    block = collect.resolve_block(rpc, args.block)
    vaults = sorted(at_end)
    tag = hex(block["number"])
    now = {v: "0x" + r[-40:] for v, r in zip(vaults, collect.calls_ok(
        rpc, [("eth_call", [{"to": v, "data": collect.SEL["governor"]}, tag]) for v in vaults], "governor()"))}
    logs = []
    for i in range(0, len(vaults), 100):
        logs += collect.get_logs(rpc, vaults[i:i + 100], [collect.TOPICS["GovernorTransferred"]],
                                 snap["ethereum"]["start_block"], block["number"], 100_000)
    events = sorted((collect.decode_log(log) for log in logs), key=lambda e: (e["block"], e["log_index"]))
    blocks = sorted({e["block"] for e in events})
    times = {b: int(h["timestamp"], 16) for b, h in zip(blocks, collect.calls_ok(
        rpc, [("eth_getBlockByNumber", [hex(b), False]) for b in blocks], "headers"))}

    rows = []
    for v in vaults:
        start = at_end[v]["governor"]
        if now[v] == start:
            continue
        hops = [e for e in events if e["vault"] == v and times[e["block"]] >= end]
        if not hops or hops[0]["previous"] != start or hops[-1]["next"] != now[v]:
            raise SystemExit(f"{at_end[v]['name']}: governor() and the transfers since the quarter's end disagree")
        rows.append([v, at_end[v]["name"], start, now[v], at_end[v]["projected_fee_usdt"],
                     "; ".join(f"{utc(times[e['block']])} {e['previous']} -> {e['next']} ({e['transaction_hash']})" for e in hops)])
    rows.sort(key=lambda r: -float(r[4]))

    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "governor-payees.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["vault", "name", "governor_at_quarter_end", "payee", "fee_usdt", "transfers"])
        w.writerows(rows)
    meta = {"quarter_end_utc": summary["quarter"]["end_utc"], "block": block["number"], "block_hash": block["hash"],
            "time_utc": utc(block["timestamp"]), "rpc_host": rpc.host, "vaults": len(rows),
            "fee_usdt": f"{sum(float(r[4]) for r in rows):.6f}"}
    (args.out / "governor-payees.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(meta, indent=1))


if __name__ == "__main__":
    main()
