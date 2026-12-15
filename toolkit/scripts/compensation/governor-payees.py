#!/usr/bin/env python3
"""List the governor fees that go to a vault's latest governor rather than the governor that earned them.

A vault's governor fees for the quarter, whoever governed when they were earned, are paid to its
governor() at --block (default: finalized). For each vault with fees in a compute-quarter.py
result folder, every governor that earned a fee and is not the vault's latest governor gets a row.
Writes, for compute-quarter.py --governor-payees:

  governor-payees.csv   vault, name, governor (who earned the fee), payee, fee_usdt, and the
                        transfers from that governor to the payee
  governor-payees.json  the block read and its time, and the RPC host

A governor's own deposits are delegator amounts and stay with its address.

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
    snap = json.loads((args.chain / "snapshot.json").read_text(encoding="utf-8"))
    with (args.results / "governors.csv").open(encoding="utf-8") as f:
        earned = [r for r in csv.DictReader(f) if float(r["projected_fee_usdt"]) > 0]

    url = os.environ.get("ETH_RPC_URL") or collect.env_value(args.env, "RPC_URL")
    if not url:
        raise SystemExit(f"set ETH_RPC_URL or RPC_URL in {args.env}")
    rpc = collect.bl.Rpc(url, "ethereum", batch_size=50, workers=6)
    block = collect.resolve_block(rpc, args.block)
    vaults = sorted({r["vault"] for r in earned})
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
    for r in earned:
        v, g = r["vault"], r["governor"]
        if now[v] == g:
            continue
        history = [e for e in events if e["vault"] == v and int(e["previous"], 16) != 0]
        first = next((i for i, e in enumerate(history) if e["previous"] == g), None)
        hops = history[first:] if first is not None else []
        if not hops or hops[-1]["next"] != now[v] or any(a["next"] != b["previous"] for a, b in zip(hops, hops[1:])):
            raise SystemExit(f"{r['name']}: the transfers from {g} do not lead to governor() {now[v]}")
        rows.append([v, r["name"], g, now[v], r["projected_fee_usdt"],
                     "; ".join(f"{utc(times[e['block']])} {e['previous']} -> {e['next']} ({e['transaction_hash']})" for e in hops)])
    rows.sort(key=lambda r: (r[1], -float(r[4])))

    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "governor-payees.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["vault", "name", "governor", "payee", "fee_usdt", "transfers"])
        w.writerows(rows)
    meta = {"quarter_end_utc": summary["quarter"]["end_utc"], "block": block["number"], "block_hash": block["hash"],
            "time_utc": utc(block["timestamp"]), "rpc_host": rpc.host, "rows": len(rows),
            "vaults": len({r[0] for r in rows}), "fee_usdt": f"{sum(float(r[4]) for r in rows):.6f}"}
    (args.out / "governor-payees.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(meta, indent=1))


if __name__ == "__main__":
    main()
