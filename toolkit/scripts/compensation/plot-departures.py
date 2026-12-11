#!/usr/bin/env python3
"""When the planned deposits that a --prefunding variant stops counting left, and who bears each vault's loss.

For every vault that earns from the program start, each delegator's planned deposit that the
variant does not count before funding is traced to the withdrawals that removed it: in chain
order, leaving out ONE deposited again into a signed vault within the variant's transit
allowance (a move). Each piece is timed in days after that delegator's funding, with the
vault's fee at that moment and whether the holder left several vaults within 6 hours.

Writes departures.csv, departures.json and, for the vaults that lose under the variant:
  departures-timeline.png  each departure by days after funding, size by ONE, colour by fee
  departures-by-timing.png the lost credit split by how soon it left, overall and per vault
  loss-split.png           each vault's change split between its governor, the delegators
                           who left and the delegators who stayed

Requires Matplotlib.
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("compute_quarter", HERE / "compute-quarter.py")
cq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cq)

DAY = 86_400
ATTO = 10**18
SEVERAL_VAULTS_WITHIN = 6 * 3600
BUCKETS = (("Within 1 day", 1), ("1–7 days", 7), ("7–30 days", 30), ("After 30 days", float("inf")))
BUCKET_COLORS = ("#c8553d", "#e0a458", "#7fb3d5", "#2878b5")
GOV, LEFT, STAYED, INK, MUTED = "#c8553d", "#e0a458", "#2878b5", "#24384b", "#9aa5b1"
plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 9, "axes.spines.top": False, "axes.spines.right": False,
    "savefig.facecolor": "white", "savefig.dpi": 150, "text.color": INK, "axes.labelcolor": INK,
    "xtick.color": INK, "ytick.color": INK, "axes.titleweight": "bold", "axes.titlesize": 11,
})


def rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def seconds(utc: str) -> int:
    return int(datetime.strptime(utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def bucket(days: float) -> str:
    return next(name for name, limit in BUCKETS if days < limit)


def plain(name: str, vault: str) -> str:
    """The chart font has no emoji or CJK glyphs."""
    text = " ".join("".join(ch for ch in name if " " <= ch <= "~").split()).strip(" |-")
    return text or vault[:10]


def size(one: float) -> float:
    return 10 + 12 * one / 1e6


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--inputs", required=True, type=Path)
    p.add_argument("--chain", required=True, type=Path)
    p.add_argument("--base", required=True, type=Path, help="results under the design rule")
    p.add_argument("--variant", required=True, type=Path, help="results of a --prefunding variant, with planned-kept.csv")
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    snap = json.loads((args.chain / "snapshot.json").read_text())
    catalog = json.loads((args.inputs / "vault-catalog.json").read_text())
    names = {v["vault"].lower(): v["short_name"] for v in json.loads((args.inputs / "smooth-epos-inputs.json").read_text())["vaults"]}
    names.update({v["vault"].lower(): v["name"] for v in catalog["vaults"] if v["vault"].lower() not in names})
    commission = {v["vault"].lower(): float(v["commission_rate"]) for v in catalog["vaults"]}
    reserve = catalog["reserve"].lower()
    headers = {int(k): h["timestamp"] for k, h in snap["ethereum"]["headers"].items()}
    events = [dict(e, time=headers[e["block"]]) for e in snap["ethereum"]["events"]]

    base = {r["vault"]: r for r in rows(args.base / "vaults.csv")}
    variant = {r["vault"]: r for r in rows(args.variant / "vaults.csv")}
    signed = {v for v, r in base.items() if r["eligible"] == "True"}
    from_start = {v for v in signed if base[v]["earns_from_utc"] == "2026-09-10T14:00:00Z"}
    change = {v: float(variant[v]["projected_usdt"]) - float(base[v]["projected_usdt"]) for v in signed}
    losing = sorted((v for v in signed if change[v] < -0.5), key=lambda v: change[v])
    planned = rows(args.variant / "planned-kept.csv")
    planners = {r["delegator"] for r in planned}

    senders = defaultdict(set)
    for e in events:
        if e["event"] == "Withdraw" and e["delegator"] != e["caller"]:
            senders[e["delegator"]].add(e["caller"])
    holders = defaultdict(set)
    for receiver, s in senders.items():
        if len(s) == 1 and receiver not in planners:
            holders[next(iter(s))].add(receiver)
    redeposits = defaultdict(list)
    for e in events:
        if e["event"] == "Deposit" and e["caller"] != reserve and e["vault"] in signed:
            redeposits[e["delegator"]].append(dict(e, left=int(e["assets"])))
    fees = defaultdict(list)
    for e in events:
        if e["event"] == "FeeUpdated":
            fees[e["vault"]].append((e["time"], e["new_fee_bps"]))
    withdrawals = defaultdict(list)
    for e in events:
        if e["event"] == "Withdraw":
            withdrawals[e["caller"]].append(e)

    def fee_at(v: str, t: int) -> float:
        bps = next((b for time, b in reversed(fees[v]) if time < t), 0)
        return bps / 10_000 if bps else commission[v]

    pieces = []
    for r in planned:
        v, holder = r["vault"], r["delegator"]
        lost = round((float(r["planned_one"]) - float(r["counted_before_funding_one"])) * ATTO)
        if v not in from_start or lost < ATTO or not r["funded_utc"]:
            continue
        funded = seconds(r["funded_utc"])
        pool = sorted((d for a in {holder} | holders[holder] for d in redeposits[a]), key=lambda d: (d["block"], d["log_index"]))
        for w in sorted((e for e in withdrawals[holder] if e["vault"] == v and e["time"] >= funded),
                        key=lambda e: (e["block"], e["log_index"])):
            amount = int(w["assets"])
            for d in pool:
                if amount == 0:
                    break
                if d["left"] and (d["block"], d["log_index"]) > (w["block"], w["log_index"]) and d["time"] <= w["time"] + cq.TRANSIT:
                    m = min(amount, d["left"])
                    d["left"] -= m
                    amount -= m
            part = min(amount, lost)
            lost -= part
            if part:
                others = {e["vault"] for e in withdrawals[holder] if abs(e["time"] - w["time"]) <= SEVERAL_VAULTS_WITHIN}
                pieces.append({"vault": v, "name": names.get(v, v), "holder": holder, "one": part / ATTO,
                               "days_after_funding": (w["time"] - funded) / DAY, "time": w["time"],
                               "fee_at_the_time": fee_at(v, w["time"]), "vaults_left_within_6h": len(others)})
            if lost == 0:
                break

    with (args.out / "departures.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["vault", "name", "holder", "lost_credit_one", "days_after_funding", "time_utc", "fee_at_the_time", "vaults_left_within_6h"])
        for x in sorted(pieces, key=lambda x: (x["name"], x["time"])):
            w.writerow([x["vault"], x["name"], x["holder"], f"{x['one']:.6f}", f"{x['days_after_funding']:.2f}",
                        datetime.fromtimestamp(x["time"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), f"{x['fee_at_the_time']:g}",
                        x["vaults_left_within_6h"]])

    # Who bears each losing vault's change: its governor, the delegators who left, the delegators who stayed.
    def amounts(folder: Path):
        gov = defaultdict(float)
        for r in rows(folder / "governors.csv"):
            gov[r["vault"]] += float(r["projected_fee_usdt"])
        return gov, {(r["vault"], r["depositor"]): float(r["projected_usdt"]) for r in rows(folder / "depositors.csv")}
    left_ones = {(r["vault"], r["delegator"]) for r in planned if float(r["counted_before_funding_one"]) + 1e-6 < float(r["planned_one"])}
    (gb, db), (gv, dv) = amounts(args.base), amounts(args.variant)
    split = {}
    for v in losing:
        keys = {k for k in set(db) | set(dv) if k[0] == v}
        gone = sum(dv.get(k, 0) - db.get(k, 0) for k in keys if k in left_ones)
        stayed = sum(dv.get(k, 0) - db.get(k, 0) for k in keys if k not in left_ones)
        split[v] = {"governor": gv[v] - gb[v], "left": gone, "stayed": stayed, "total": change[v]}

    def by_bucket(selected) -> dict:
        out = {name: 0.0 for name, _ in BUCKETS}
        for x in selected:
            out[bucket(x["days_after_funding"])] += x["one"]
        return out

    overall = by_bucket(pieces)
    per_vault = {v: by_bucket([x for x in pieces if x["vault"] == v]) for v in losing}
    summary = {
        "vaults_from_start": len(from_start),
        "lost_credit_one": sum(overall.values()),
        "by_timing_one": overall,
        "losing_vaults": [{"vault": v, "name": names.get(v, v), "change_usdt": change[v], **split[v], "by_timing_one": per_vault[v]}
                          for v in losing],
        "several_vault_exits": sorted({(x["holder"], datetime.fromtimestamp(x["time"], timezone.utc).strftime("%Y-%m-%d"), x["vaults_left_within_6h"])
                                       for x in pieces if x["vaults_left_within_6h"] >= 2}),
    }
    (args.out / "departures.json").write_text(json.dumps(summary, indent=1, default=list) + "\n")

    label = {v: plain(names.get(v, v), v) for v in losing}

    # 1. Each departure by days after funding.
    fig, ax = plt.subplots(figsize=(10, 0.55 * len(losing) + 1.8))
    shown = [x for x in pieces if x["vault"] in losing]
    y = {v: i for i, v in enumerate(losing)}
    for x in shown:
        full = x["fee_at_the_time"] >= 1
        ax.scatter(x["days_after_funding"], y[x["vault"]], s=size(x["one"]), color=GOV if full else STAYED, alpha=0.7,
                   edgecolors=INK if x["vaults_left_within_6h"] >= 2 else "white", linewidths=1.6 if x["vaults_left_within_6h"] >= 2 else 0.5,
                   zorder=3)
    for day, text in ((7, "7 days"), (30, "30 days")):
        ax.axvline(day, color=MUTED, ls="--", lw=1)
        ax.text(day, len(losing) - 0.45, f" {text}", color=MUTED, fontsize=8, va="bottom")
    ax.set_yticks(range(len(losing)), [label[v] for v in losing])
    ax.set_ylim(len(losing) - 0.4, -0.6)
    ax.set_xlim(-1, max(x["days_after_funding"] for x in shown) + 3)
    ax.set_xlabel("Days after the vault was funded")
    ax.set_title("When the deposits behind each vault's loss left")
    handles = [
        Line2D([], [], marker="o", ls="", color=STAYED, markersize=7, label="Fee below 100% at the time"),
        Line2D([], [], marker="o", ls="", color=GOV, markersize=7, label="Fee 100% at the time"),
        Line2D([], [], marker="o", ls="", color="white", markeredgecolor=INK, markeredgewidth=1.6, markersize=7,
               label="Holder left several vaults within 6 hours"),
    ] + [Line2D([], [], marker="o", ls="", color=MUTED, alpha=0.6, markersize=size(m * 1e6) ** 0.5, label=f"{m:g}M ONE")
         for m in (1, 10, 50)]
    ax.legend(handles=handles, frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.16), ncol=3, fontsize=8)
    fig.tight_layout()
    fig.savefig(args.out / "departures-timeline.png")
    plt.close(fig)

    # 2. The lost credit by how soon it left, overall and per losing vault.
    bars = [(f"All {len(from_start)} vaults earning from 10 Sep ({sum(overall.values()) / 1e6:,.0f}M ONE)", overall)] + \
           [(f"{label[v]} ({sum(per_vault[v].values()) / 1e6:,.1f}M ONE)", per_vault[v]) for v in losing]
    fig, ax = plt.subplots(figsize=(10, 0.5 * len(bars) + 1.6))
    for i, (_, values) in enumerate(bars):
        total = sum(values.values()) or 1
        left = 0.0
        for (name, _), color in zip(BUCKETS, BUCKET_COLORS):
            share = 100 * values[name] / total
            ax.barh(i, share, left=left, color=color, label=name if i == 0 else None)
            if share >= 8:
                ax.text(left + share / 2, i, f"{share:.0f}%", ha="center", va="center", color="white", fontsize=8)
            left += share
    ax.set_yticks(range(len(bars)), [b[0] for b in bars])
    ax.invert_yaxis()
    ax.set_xlim(0, 100)
    ax.set_xlabel("Share of the planned deposit no longer counted (%)")
    ax.set_title("How soon after funding the deposits left")
    ax.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.2), ncol=4, fontsize=8)
    fig.tight_layout()
    fig.savefig(args.out / "departures-by-timing.png")
    plt.close(fig)

    # 3. Who bears each losing vault's change.
    fig, ax = plt.subplots(figsize=(10, 0.55 * len(losing) + 1.6))
    h = 0.26
    for i, v in enumerate(losing):
        s = split[v]
        ax.barh(i - h, s["governor"], height=h, color=GOV, label="Governor" if i == 0 else None)
        ax.barh(i, s["left"], height=h, color=LEFT, label="Delegators who left" if i == 0 else None)
        ax.barh(i + h, s["stayed"], height=h, color=STAYED, label="Delegators who stayed" if i == 0 else None)
        ax.text(max(s["stayed"], 0) + 150, i, f"net {s['total']:+,.0f}", va="center", fontsize=8)
    ax.axvline(0, color=INK, lw=0.8)
    ax.set_yticks(range(len(losing)), [label[v] for v in losing])
    ax.invert_yaxis()
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f"{x:+,.0f}"))
    ax.set_xlabel("Change in projected Q1 compensation (USDT)")
    ax.set_title("Who gains and who loses inside these vaults")
    ax.legend(frameon=False, loc="lower left", fontsize=8)
    fig.tight_layout()
    fig.savefig(args.out / "loss-split.png")
    plt.close(fig)
    print(json.dumps({k: summary[k] for k in ("lost_credit_one", "by_timing_one")}, indent=1))


if __name__ == "__main__":
    main()
