#!/usr/bin/env python3
"""Charts for a compute-quarter.py result folder. Requires Matplotlib and NumPy.

  vault-allocation.png      projected quarter per eligible vault, governor and depositor parts
  small-vault-advantage.png share of the pool and depositors' USDT per 1M ONE against deposits
  payout-distribution.png   projected payout per address: histogram and Lorenz curve
  payout-bands.png          addresses and USDT by payout size, with the $1 minimum
  quarter-timeline.png      eligible vaults, their deposits, and the governors' part of the pool over the quarter
  fees.png                  eligible vaults by current fee, and the USDT their governors receive
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

GOV, DEP, MUTED, INK = "#c8553d", "#2878b5", "#9aa5b1", "#24384b"
plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 10, "axes.spines.top": False, "axes.spines.right": False,
    "savefig.facecolor": "white", "savefig.dpi": 150, "text.color": INK, "axes.labelcolor": INK,
    "xtick.color": INK, "ytick.color": INK, "axes.titleweight": "bold", "axes.titlesize": 11,
})


def rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def label(row: dict, width: int = 30) -> str:
    text = re.sub(r"[^\x20-\x7e]", "", row["name"]).strip(" |-")
    text = re.sub(r"\s+", " ", text) or row["vault"][:10]
    return text if len(text) <= width else text[:width - 1] + "…"


def when(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def vault_allocation(vaults: list[dict], out: Path, as_of: str) -> None:
    v = [r for r in vaults if r["eligible"] == "True"]
    v.sort(key=lambda r: float(r["projected_usdt"]))
    gov = np.array([float(r["projected_governor_usdt"]) for r in v])
    dep = np.array([float(r["projected_depositors_usdt"]) for r in v])
    fig, ax = plt.subplots(figsize=(9, 0.24 * len(v) + 1.4))
    y = np.arange(len(v))
    ax.barh(y, dep, color=DEP, label="Depositors")
    ax.barh(y, gov, left=dep, color=GOV, label="Governor (fee)")
    ax.set_yticks(y, [label(r) for r in v], fontsize=8)
    ax.set_xlabel("Projected Q1 compensation (USDT)")
    ax.set_title(f"Projected Q1 compensation per eligible vault (as of {as_of})")
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f"{x:,.0f}"))
    ax.legend(loc="lower right", frameon=False)
    ax.margins(y=0.01)
    fig.tight_layout()
    fig.savefig(out / "vault-allocation.png")
    plt.close(fig)


def small_vault_advantage(vaults: list[dict], out: Path) -> None:
    v = [r for r in vaults if r["eligible"] == "True" and float(r["deposits_now_one"]) > 0]
    s = np.array([float(r["deposits_now_one"]) for r in v]) / 1e6
    share = np.array([float(r["share_now_pct"]) for r in v])
    fee = np.array([float(r["fee_now_pct"]) for r in v])
    rate = np.array([float(r["depositors_usdt_per_1m_one_per_quarter_now"] or 0) for r in v])
    fig, (a, b) = plt.subplots(1, 2, figsize=(11, 4.2))
    grid = np.logspace(np.log10(s.min() * 0.8), np.log10(s.max() * 1.2), 200)
    h = 50.0
    w = grid / np.sqrt(grid + h)
    total_w = np.sum(s / np.sqrt(s + h))
    a.loglog(grid, 100 * w / total_w, color=MUTED, lw=1.5, label="Smooth EPoS curve, others fixed")
    a.loglog(grid, 100 * grid / s.sum(), color=MUTED, lw=1, ls="--", label="Proportional to deposits")
    a.scatter(s, share, color=DEP, s=22, zorder=3, label="Eligible vaults now")
    a.set_xlabel("Counted deposit now (million ONE)")
    a.set_ylabel("Share of the quarter's pool (%)")
    a.set_title("Share of the pool against deposits")
    a.legend(frameon=False, fontsize=8)
    keep = fee < 100
    b.scatter(s[keep], rate[keep], color=DEP, s=22, label="Fee below 100%")
    b.scatter(s[~keep], rate[~keep], color=GOV, marker="x", s=26, label="Fee 100%: depositors get 0")
    b.set_xscale("log")
    b.set_xlabel("Counted deposit now (million ONE)")
    b.set_ylabel("Depositors' USDT per 1M ONE per quarter")
    b.set_title("What depositors earn per 1M ONE, after the fee")
    b.legend(frameon=False, fontsize=8)
    fig.tight_layout()
    fig.savefig(out / "small-vault-advantage.png")
    plt.close(fig)


def payout_distribution(payouts: list[dict], summary: dict, out: Path) -> None:
    x = np.sort(np.array([float(r["projected_total_usdt"]) for r in payouts if float(r["projected_total_usdt"]) > 0]))
    fig, (a, b) = plt.subplots(1, 2, figsize=(11, 4.2))
    bins = np.logspace(np.log10(max(x.min(), 1e-3)), np.log10(x.max()), 40)
    a.hist(np.clip(x, bins[0], None), bins=bins, color=DEP)
    a.set_xscale("log")
    a.set_xlabel("Projected Q1 payout per address (USDT, log scale)")
    a.set_ylabel("Addresses")
    d = summary["distribution_projected"]["per_address_total_usdt"]
    a.axvline(d["median"], color=INK, ls="--", lw=1)
    a.text(d["median"], a.get_ylim()[1] * 0.95, f"  median {d['median']:,.2f}", va="top", fontsize=8)
    a.set_title(f"{d['count']:,} addresses: governors and depositors")
    cum = np.concatenate([[0], np.cumsum(x) / x.sum()])
    pop = np.linspace(0, 1, len(cum))
    b.plot(pop * 100, cum * 100, color=DEP, lw=2)
    b.plot([0, 100], [0, 100], color=MUTED, ls="--", lw=1)
    b.set_xlabel("Addresses, smallest to largest (%)")
    b.set_ylabel("Share of the payout (%)")
    b.set_title(f"Concentration (Gini {d['gini']:.2f}; top 10 get {100 * d['top_10_share']:.0f}%)")
    fig.tight_layout()
    fig.savefig(out / "payout-distribution.png")
    plt.close(fig)


BANDS = (("Under $1 (not paid)", 0, 1), ("$1–10", 1, 10), ("$10–100", 10, 100), ("$100–1,000", 100, 1_000),
         ("$1,000–10,000", 1_000, 10_000), ("Over $10,000", 10_000, float("inf")))


def payout_bands(payouts: list[dict], out: Path) -> None:
    counts, totals = [], []
    for name, lo, hi in BANDS:
        if lo == 0:
            sel = [float(r["projected_total_usdt"]) for r in payouts
                   if float(r["projected_payout_usdt"]) == 0 and float(r["projected_total_usdt"]) > 0]
        else:
            sel = [float(r["projected_payout_usdt"]) for r in payouts if lo <= float(r["projected_payout_usdt"]) < hi]
        counts.append(len(sel))
        totals.append(sum(sel))
    names = [n for n, _, _ in BANDS]
    colors = [MUTED] + [DEP] * (len(BANDS) - 1)
    fig, (a, b) = plt.subplots(1, 2, figsize=(11, 3.8), sharey=True)
    a.barh(names, counts, color=colors)
    for i, c in enumerate(counts):
        a.text(c, i, f" {c:,}", va="center", fontsize=8)
    a.set_xlabel("Addresses")
    a.set_title("How many addresses get each amount")
    a.invert_yaxis()
    a.set_xlim(0, max(counts) * 1.18)
    b.barh(names, totals, color=colors)
    for i, t in enumerate(totals):
        b.text(t, i, f" {t:,.0f}", va="center", fontsize=8)
    b.set_xlabel("USDT")
    b.set_title("How much each group gets in total")
    b.set_xlim(0, max(totals) * 1.22)
    b.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f"{x / 1000:,.0f}k"))
    fig.tight_layout()
    fig.savefig(out / "payout-bands.png")
    plt.close(fig)


def quarter_timeline(timeline: list[dict], summary: dict, out: Path) -> None:
    t = [when(r["time_utc"]) for r in timeline]
    q = summary["quarter"]
    start, end = when(q["start_utc"]), when(q["end_utc"])
    elig = [int(r["eligible_vaults"]) for r in timeline]
    deps = [float(r["eligible_deposits_one"]) / 1e6 for r in timeline]
    fig, (a, b) = plt.subplots(2, 1, figsize=(10, 6), sharex=True)
    a.step(t, elig, where="post", color=INK, lw=1.5)
    a.set_ylabel("Eligible vaults", color=INK)
    a2 = a.twinx()
    a2.step(t, deps, where="post", color=DEP, lw=1.5)
    a2.set_ylabel("Eligible deposits (million ONE)", color=DEP)
    a2.spines["right"].set_visible(True)
    a.set_title("Eligible vaults (black) and their counted deposits (blue) during Q1")
    as_of = when(summary["as_of"]["time_utc"])
    gov = [float(r["governor_pct"]) for r in timeline]
    b.step(t, gov, where="post", color=GOV, lw=1.5, label="Accrued")
    b.plot([as_of, end], [gov[-1], gov[-1]], color=GOV, ls="--", lw=1.5, label="Projected at today's state")
    b.axvline(as_of, color=INK, lw=0.8, ls=":")
    b.text(as_of, 2, " as of", color=INK, fontsize=8)
    b.set_ylim(0, max(gov) * 1.15)
    b.set_ylabel("Governors' part of the pool (%)")
    b.set_title("Share of the pool going to governor fees at each moment")
    b.legend(frameon=False, loc="upper left")
    b.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    b.set_xlim(start, end)
    fig.tight_layout()
    fig.savefig(out / "quarter-timeline.png")
    plt.close(fig)


def fees(vaults: list[dict], summary: dict, out: Path) -> None:
    v = [r for r in vaults if r["eligible"] == "True"]
    buckets = [("under 7%", lambda f: f < 7), ("7%", lambda f: f == 7), ("7–20%", lambda f: 7 < f <= 20),
               ("20–99%", lambda f: 20 < f < 100), ("100%", lambda f: f == 100)]
    counts, gov = [], []
    for _, test in buckets:
        sel = [r for r in v if test(float(r["fee_now_pct"]))]
        counts.append(len(sel))
        gov.append(sum(float(r["projected_governor_usdt"]) for r in sel))
    fig, (a, b) = plt.subplots(1, 2, figsize=(11, 3.8))
    names = [n for n, _ in buckets]
    a.bar(names, counts, color=[DEP, DEP, DEP, GOV, GOV])
    for i, c in enumerate(counts):
        a.text(i, c, str(c), ha="center", va="bottom")
    a.set_ylabel("Eligible vaults")
    a.yaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
    a.set_title("Eligible vaults by current fee")
    p = summary["projected"]
    parts = [float(p["governors_usdt"]), float(p["depositors_usdt"])]
    b.pie(parts, labels=[f"Governors\n{parts[0]:,.0f} USDT", f"Depositors\n{parts[1]:,.0f} USDT"], colors=[GOV, DEP],
          startangle=90, counterclock=False, wedgeprops={"width": 0.42}, autopct="%1.0f%%", pctdistance=0.78,
          textprops={"color": INK})
    b.set_title("Projected Q1 split")
    fig.tight_layout()
    fig.savefig(out / "fees.png")
    plt.close(fig)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", required=True, type=Path, help="compute-quarter.py output folder")
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    summary = json.loads((args.results / "summary.json").read_text(encoding="utf-8"))
    vaults = rows(args.results / "vaults.csv")
    as_of = summary["as_of"]["time_utc"].replace("T", " ").replace("Z", " UTC")
    vault_allocation(vaults, args.out, as_of)
    small_vault_advantage(vaults, args.out)
    payout_distribution(rows(args.results / "payouts.csv"), summary, args.out)
    payout_bands(rows(args.results / "payouts.csv"), args.out)
    quarter_timeline(rows(args.results / "timeline.csv"), summary, args.out)
    fees(vaults, summary, args.out)


if __name__ == "__main__":
    main()
