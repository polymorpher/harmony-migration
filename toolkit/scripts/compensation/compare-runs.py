#!/usr/bin/env python3
"""Compare compute-quarter.py result folders against a base run: projected Q1 per vault and payouts per address.

Writes vaults-compared.csv, payouts-compared.csv and compared.json to --out, and with
Matplotlib installed, vault-changes.png (the vaults whose amount changes most).

With --planned-kept (a variant's planned-kept.csv), also groups the projected quarter by
recipient in groups.csv and where-money-goes.png: governor fees, and depositor payments by
whether the delegator kept its planned deposit in full, in part, or not at all, or had none
in that vault.

  compare-runs.py --base results --variant idea-1/results-kept-to-end --variant ... --out idea-1
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from decimal import Decimal
from pathlib import Path


def rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def label(name: str, vault: str, width: int = 28) -> str:
    text = re.sub(r"\s+", " ", re.sub(r"[^\x20-\x7e]", "", name)).strip(" |-") or vault[:10]
    return text if len(text) <= width else text[:width - 1] + "…"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base", required=True, type=Path)
    p.add_argument("--variant", required=True, type=Path, action="append")
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--chart-vaults", type=int, default=24)
    p.add_argument("--planned-kept", type=Path, help="a variant's planned-kept.csv, to group payments by recipient")
    p.add_argument("--labels", nargs="+", help="chart names for the base run and then each variant")
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    names = [v.name.removeprefix("results-") for v in args.variant]
    if args.labels and len(args.labels) != len(names) + 1:
        raise SystemExit("--labels needs one name for the base run and one per variant")
    shown_as = dict(zip(["base"] + names, args.labels or ["base"] + names))

    vaults = {r["vault"]: r for r in rows(args.base / "vaults.csv") if r["eligible"] == "True"}
    variants = [{r["vault"]: r for r in rows(v / "vaults.csv")} for v in args.variant]
    table = []
    for key, base in vaults.items():
        row = {"vault": key, "name": base["name"], "starting_deposit_one": base["starting_deposit_one"],
               "deposits_now_one": base["deposits_now_one"], "fee_now_pct": base["fee_now_pct"],
               "base_usdt": Decimal(base["projected_usdt"]), "base_governor_usdt": Decimal(base["projected_governor_usdt"])}
        for n, var in zip(names, variants):
            row[f"{n}_usdt"] = Decimal(var[key]["projected_usdt"])
            row[f"{n}_governor_usdt"] = Decimal(var[key]["projected_governor_usdt"])
            row[f"{n}_change_usdt"] = row[f"{n}_usdt"] - row["base_usdt"]
        table.append(row)
    table.sort(key=lambda r: r[f"{names[0]}_change_usdt"])
    header = list(table[0])
    with (args.out / "vaults-compared.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows([[r[k] for k in header] for r in table])

    base_pay = {r["address"]: Decimal(r["projected_payout_usdt"]) for r in rows(args.base / "payouts.csv")}
    var_pay = [{r["address"]: Decimal(r["projected_payout_usdt"]) for r in rows(v / "payouts.csv")} for v in args.variant]
    addresses = sorted(set(base_pay).union(*var_pay))
    pay = [[a, base_pay.get(a, Decimal(0))] + [vp.get(a, Decimal(0)) for vp in var_pay] for a in addresses]
    pay.sort(key=lambda r: r[2] - r[1])
    with (args.out / "payouts-compared.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["address", "base_payout_usdt"] + [f"{n}_payout_usdt" for n in names])
        w.writerows(pay)

    def summary(i: int, n: str) -> dict:
        changes = [r[f"{n}_change_usdt"] for r in table]
        deltas = [r[2 + i] - r[1] for r in pay]
        base_summary = json.loads((args.base / "summary.json").read_text())
        var_summary = json.loads((args.variant[i] / "summary.json").read_text())
        return {
            "moved_between_vaults_usdt": f"{sum(c for c in changes if c > 0):.2f}",
            "vaults_losing": sum(1 for c in changes if c < 0),
            "vaults_gaining": sum(1 for c in changes if c > 0),
            "governors_usdt": [base_summary["projected"]["governors_usdt"], var_summary["projected"]["governors_usdt"]],
            "depositors_usdt": [base_summary["projected"]["depositors_usdt"], var_summary["projected"]["depositors_usdt"]],
            "paid_usdt": [base_summary["payout_projected"]["paid_usdt"], var_summary["payout_projected"]["paid_usdt"]],
            "addresses_paid": [base_summary["payout_projected"]["addresses_paid"], var_summary["payout_projected"]["addresses_paid"]],
            "addresses_losing": sum(1 for d in deltas if d < 0),
            "addresses_gaining": sum(1 for d in deltas if d > 0),
            "addresses_losing_over_100_usdt": sum(1 for d in deltas if d < -100),
            "planned_counted_before_funding_one": [base_summary["rule"]["planned_counted_before_funding_one"],
                                                   var_summary["rule"]["planned_counted_before_funding_one"]],
        }

    out = {"base": str(args.base), "variants": {n: summary(i, n) for i, n in enumerate(names)}}
    groups = recipient_groups(args) if args.planned_kept else None
    if groups:
        out["groups"] = groups
    (args.out / "compared.json").write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(out, indent=1))

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9, "axes.spines.top": False, "axes.spines.right": False,
                         "savefig.facecolor": "white", "savefig.dpi": 150})
    k = args.chart_vaults // 2
    losing = [r for r in table if r[f"{names[0]}_change_usdt"] < 0][:k]
    gaining = [r for r in table if r[f"{names[0]}_change_usdt"] > 0][-k:]
    shown = losing + gaining
    fig, ax = plt.subplots(figsize=(9.5, 0.3 * len(shown) + 1.4))
    height = 0.8 / len(names)
    colors = ["#c8553d", "#e0a458", "#2878b5"]
    for i, n in enumerate(names):
        y = [j + (i - (len(names) - 1) / 2) * height for j in range(len(shown))]
        ax.barh(y, [float(r[f"{n}_change_usdt"]) for r in shown], height=height, color=colors[i % 3], label=shown_as[n])
    ax.set_yticks(range(len(shown)), [label(r["name"], r["vault"]) for r in shown])
    ax.axvline(0, color="#24384b", lw=0.8)
    ax.set_xlabel("Change in projected Q1 compensation (USDT)")
    ax.set_title(f"Change per vault: the {len(losing)} that lose most and the {len(gaining)} that gain most")
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f"{x:+,.0f}"))
    ax.legend(frameon=False, loc="lower right")
    fig.tight_layout()
    fig.savefig(args.out / "vault-changes.png")
    plt.close(fig)

    if groups:
        runs = ["base"] + names
        fig, ax = plt.subplots(figsize=(9.5, 1.0 + 0.75 * len(runs)))
        palette = ["#c8553d", "#2878b5", "#7fb3d5", "#e0a458", "#9aa5b1"]
        left = [0.0] * len(runs)
        for g, color in zip(GROUPS, palette):
            values = [float(groups[r][g]) for r in runs]
            ax.barh(range(len(runs)), values, left=left, color=color, label=g)
            for j, x in enumerate(values):
                if x > 12_000:
                    ax.text(left[j] + x / 2, j, f"{x / 1000:,.0f}k", ha="center", va="center", color="white", fontsize=8)
            left = [a + b for a, b in zip(left, values)]
        ax.set_yticks(range(len(runs)), [shown_as[r] for r in runs])
        ax.invert_yaxis()
        ax.set_xlim(0, max(left) * 1.001)
        ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f"{x:,.0f}"))
        ax.set_xlabel("Projected Q1 compensation (USDT)")
        ax.set_title("Where the 343,000 USDT goes")
        ax.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.32), ncol=3, fontsize=8)
        fig.tight_layout()
        fig.savefig(args.out / "where-money-goes.png")
        plt.close(fig)


GROUPS = ("Governor fees", "Delegators who kept their planned deposit", "Delegators who kept part of it",
          "Delegators who left", "Delegators with no planned deposit in the vault")


def recipient_groups(args: argparse.Namespace) -> dict:
    """run -> group -> projected USDT, grouping each depositor position by what the variant counted of its plan."""
    plan = {}
    for r in rows(args.planned_kept):
        planned, counted = Decimal(r["planned_one"]), Decimal(r["counted_before_funding_one"])
        plan[(r["vault"], r["delegator"])] = GROUPS[1] if counted >= planned else GROUPS[3] if counted == 0 else GROUPS[2]
    out = {}
    for name, folder in [("base", args.base)] + [(v.name.removeprefix("results-"), v) for v in args.variant]:
        totals = {g: Decimal(0) for g in GROUPS}
        for r in rows(folder / "governors.csv"):
            totals[GROUPS[0]] += Decimal(r["projected_fee_usdt"])
        for r in rows(folder / "depositors.csv"):
            totals[plan.get((r["vault"], r["depositor"]), GROUPS[4])] += Decimal(r["projected_usdt"])
        out[name] = {g: f"{x:.2f}" for g, x in totals.items()}
    with (args.out / "groups.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["group"] + list(out))
        w.writerows([[g] + [out[n][g] for n in out] for g in GROUPS])
    return out


if __name__ == "__main__":
    main()
