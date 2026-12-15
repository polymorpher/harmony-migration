#!/usr/bin/env python3
"""Smooth EPoS governor and depositor compensation for one quarter, offline.

Reads the pinned inputs (design starting deposits, the agreement eligibility audit, the
original funding plans, the 2026-10-29 deposit audit, the vault catalog) and a snapshot
from collect-vault-state.py, replays the quarter with compensation_lib, and writes:

  vaults.csv      one row per vault: eligibility, current rate, accrued and projected USDT
  governors.csv   governor fees per vault and governor (a transfer splits them by period)
  depositors.csv  depositor payments per vault and depositor
  payouts.csv     everything one address receives, governor fees plus depositor payments
  timeline.csv    total eligible weight, eligible vaults and deposits after each change
  summary.json    as-of blocks, policy, totals, distribution statistics and checks

"Accrued" covers the quarter's start to the snapshot's Ethereum block. "Projected" adds
the rest of the quarter at the snapshot's state: no further deposits, withdrawals, fee or
governor changes, or signatures. With a snapshot at or after the quarter's end, both are
the complete quarter. USDT amounts are rounded down to 6 decimals.

The payout in payouts.csv is each address's projected total (governor fees plus depositor
payments, added across vaults before rounding) rounded down to 0.01 USDT; a total under
1 USDT is not paid. Nothing unpaid carries over to the next quarter. With
--governor-payees (from governor-payees.py), a vault's governor fees are paid to the listed
payee, the vault's latest governor, whoever earned them; governors.csv shows who earned each
fee and `paid_to`. A governor's own deposits stay delegator amounts of its address.

Eligibility (as the claim portal applies it): every deployed vault takes part once its
governors.country agreement is signed; a signature through 2026-10-01 UTC earns from the
program start, a later one from its own time. `--program roster` limits this to the
design's 83 migration vaults with a starting deposit.

Planned starting deposits count from the program start, for the delegator they were
planned for, until the reserve credit that funds them. The rule in force (`--prefunding
kept-in-program-to-end`, the default since 2026-12-09) counts each one only up to the
lowest amount the delegator kept across every signed vault from its funding to the
snapshot (or the quarter's end): it follows the delegator's address and any address that
received withdrawals only from it (and has no planned deposit of its own), counts ONE
withdrawn and deposited again into a signed vault within 7 days as kept, and what the
delegator kept beyond its vault's own lowest balance tops up the vaults it left, in
proportion to what each is short. planned-kept.csv lists each planned deposit and how much
of it counts. For comparison: `full` counts every planned deposit in full (the design as
first written); `kept-to-end` and `kept-30-days` measure the lowest balance in the one vault
only, to the end or over the 30 days after funding; `kept-in-program-30-days` measures
across vaults over the 30 days after funding.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal, getcontext
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import compensation_lib as lib  # noqa: E402

MICRO = Decimal("0.000001")
DAY = 86_400
# mode -> (where the kept balance is measured, window after funding; 0: to the end)
PREFUNDING = {
    "full": None,
    "kept-to-end": ("vault", 0),
    "kept-30-days": ("vault", 30 * DAY),
    "kept-in-program-to-end": ("program", 0),
    "kept-in-program-30-days": ("program", 30 * DAY),
}
TRANSIT = lib.TRANSIT
PAYOUT_STEP = Decimal("0.01")
PAYOUT_MINIMUM = Decimal(1)
ANCHOR_BLOCK = 26_295_327  # the 2026-10-29 deposit audit's block


def utc(seconds: int | None) -> str:
    return "" if seconds is None else datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def usdt(x: Decimal) -> str:
    return str(x.quantize(MICRO, rounding=ROUND_DOWN))


def one_text(atto: int) -> str:
    return str((Decimal(atto) / lib.ATTO).quantize(MICRO, rounding=ROUND_DOWN))


def payout(total: Decimal) -> Decimal:
    paid = total.quantize(PAYOUT_STEP, rounding=ROUND_DOWN)
    return paid if paid >= PAYOUT_MINIMUM else Decimal(0)


def pct(x: Decimal) -> str:
    return str((x * 100).quantize(Decimal("0.0001")))


def verified(folder: Path) -> dict[str, str]:
    pinned = {}
    for line in (folder / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(maxsplit=1)
            pinned[name.lstrip("*")] = digest
            if hashlib.sha256((folder / name.lstrip("*")).read_bytes()).hexdigest() != digest:
                raise SystemExit(f"{folder / name} does not match its SHA-256")
    return pinned


def load(folder: Path, name: str):
    return json.loads((folder / name).read_text(encoding="utf-8"))


def write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with path.open("w", newline="", encoding="utf-8") as out:
        w = csv.writer(out, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def gini(values: list[float]) -> float:
    xs = sorted(v for v in values if v > 0)
    n = len(xs)
    if n == 0:
        return 0.0
    return sum((2 * (i + 1) - n - 1) * x for i, x in enumerate(xs)) / (n * sum(xs))


def distribution(values: list[float]) -> dict:
    xs = sorted((v for v in values if v > 0), reverse=True)
    if not xs:
        return {"count": 0}
    total = sum(xs)
    q = statistics.quantiles(xs, n=10) if len(xs) > 1 else [xs[0]] * 9
    return {
        "count": len(xs),
        "total": round(total, 6),
        "mean": round(total / len(xs), 6),
        "median": round(statistics.median(xs), 6),
        "p10": round(q[0], 6),
        "p90": round(q[8], 6),
        "max": round(xs[0], 6),
        "min": round(xs[-1], 6),
        "top_10_share": round(sum(xs[:10]) / total, 6),
        "top_1pct_share": round(sum(xs[:max(1, len(xs) // 100)]) / total, 6),
        "gini": round(gini(xs), 6),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--inputs", required=True, type=Path)
    p.add_argument("--chain", required=True, type=Path, help="collect-vault-state.py output")
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--quarter", type=int, default=1)
    p.add_argument("--program", choices=("deployed", "roster"), default="deployed")
    p.add_argument("--governor-payees", type=Path,
                   help="governor-payees.py output: pay a vault's fees earned by `governor` to `payee` instead")
    p.add_argument("--prefunding", choices=tuple(PREFUNDING), default="kept-in-program-to-end",
                   help="how a planned starting deposit counts before funding (default: kept-in-program-to-end)")
    args = p.parse_args()
    getcontext().prec = lib.PRECISION

    inputs_sha = verified(args.inputs)
    chain_sha = verified(args.chain)
    payees, payees_meta = {}, None
    if args.governor_payees:
        raw = args.governor_payees.read_bytes()
        with args.governor_payees.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                payees[(r["vault"].lower(), r["governor"].lower())] = r["payee"].lower()
        payees_meta = {"file": args.governor_payees.name, "sha256": hashlib.sha256(raw).hexdigest(), "rows": len(payees),
                       "vaults": len({v for v, _ in payees})}
    catalog = load(args.inputs, "vault-catalog.json")
    design = load(args.inputs, "smooth-epos-inputs.json")
    eligibility = load(args.inputs, "current-eligibility.json")
    plans = load(args.inputs, "funding-plan-reconciliation.json")
    principal = load(args.inputs, "current-vault-principal.json")
    positions = load(args.inputs, "positions.json")
    snap = load(args.chain, "snapshot.json")
    eth, base = snap["ethereum"], snap["base"]
    reserve = catalog["reserve"].lower()
    q = lib.quarter(args.quarter)
    as_of = eth["block"]["timestamp"]
    if as_of < q.start:
        raise SystemExit(f"the snapshot ({utc(as_of)}) is before quarter {q.number}")
    complete = as_of >= q.end

    listed = {v["vault"].lower(): v for v in catalog["vaults"]}
    starting = {v["vault"].lower(): int(v["initial_deposit_atto"]) for v in design["vaults"]}
    roster = {v for v, s in starting.items() if s > 0}
    audited = {v["vault_address"].lower(): v for v in eligibility["vaults"]}
    deployed = set(eth["vaults"])
    program = sorted(deployed | roster) if args.program == "deployed" else sorted(roster)
    missing = [v for v in program if v not in listed]
    if missing:
        raise SystemExit(f"vaults not in the catalog: {missing}")

    # Earning start per vault: the audit's accepted signatures, else the earliest live one. A
    # signature counts on an agreement governors.country published; the saved lists are the
    # snapshot's agreements.json, the catalog's and the audit's.
    published = (set(snap["website_agreement_ids"].values())
                 | {(v.get("agreement") or {}).get("id", "").lower() for v in catalog["vaults"]}
                 | {v["current_website_agreement_id"].lower() for v in eligibility["vaults"] if v.get("current_website_agreement_id")})
    live = defaultdict(list)
    for r in base["signatures"]:
        if 0 < r["timestamp"] <= min(as_of, q.end):
            live[r["vault"]].append(r)
    signing = {}
    for v in program:
        row = audited.get(v)
        if row and row["accepted_agreement_ids"]:
            first = int(row["earliest_accepted_signature_unix"])
            if lib.earns_from(first) != int(row["effective_start_unix"]):
                raise SystemExit(f"{row['name']}: audit earning start does not follow the grace rule")
            accepted = {i.lower() for i in row["accepted_agreement_ids"]}
            signed = next(e["agreement_id"].lower() for e in row["signature_evidence"]
                          if e["agreement_id"].lower() in accepted and int(e["actual_signature_unix"]) == first)
            signing[v] = {"first": first, "earns": lib.earns_from(first), "agreement": signed,
                          "source": f"audit, Base block {eligibility['snapshot_block']}"}
        elif live[v]:
            r = min(live[v], key=lambda r: r["timestamp"])
            signing[v] = {"first": r["timestamp"], "earns": lib.earns_from(r["timestamp"]), "agreement": r["agreement_id"],
                          "source": f"live, Base block {base['block']['number']} ({r['signer_role']} signature)"}
    has_agreement = {v for v in program if (listed[v].get("agreement") or snap["website_agreement_ids"].get(listed[v]["validator"].lower())
                                            or (audited.get(v) or {}).get("current_website_agreement_id"))}

    # Planned starting deposits count from the start until the reserve credit that funds them.
    funding_at = {}
    pending = defaultdict(lambda: defaultdict(int))
    for r in plans["rows"]:
        v, d, amount = r["vault_address"].lower(), r["delegator_address"].lower(), int(r["planned_deposit_atto"])
        pending[v][d] += amount
        key = (r["event"]["block"], r["event"]["log_index"])
        if key in funding_at:
            raise SystemExit(f"two plan rows match the deposit at {key}")
        funding_at[key] = (v, d, amount)
    for v in roster:
        if sum(pending[v].values()) != starting[v]:
            raise SystemExit(f"{v}: funding plans do not add up to the design's starting deposit")

    headers = {int(k): h for k, h in eth["headers"].items()}
    changes, funded, constructor, reserve_credits = [], set(), {}, set()
    for e in eth["events"]:
        t, order, v = headers[e["block"]]["timestamp"], (e["block"], e["log_index"]), e["vault"]
        if e["event"] == "Deposit":
            changes.append(lib.Change(t, v, "credit", owner=e["delegator"], amount=int(e["assets"]), order=order + (0,)))
            if e["caller"] == reserve:
                reserve_credits.add(changes[-1])
            plan = funding_at.get(order)
            if plan:
                if (v, e["delegator"], int(e["assets"])) != plan or e["caller"] != reserve:
                    raise SystemExit(f"the deposit at {order} does not match its funding plan row")
                changes.append(lib.Change(t, v, "fund", owner=e["delegator"], amount=int(e["assets"]), order=order + (1,)))
                funded.add(order)
        elif e["event"] == "Withdraw":
            changes.append(lib.Change(t, v, "debit", owner=e["caller"], amount=int(e["assets"]), order=order + (0,)))
        elif e["event"] == "FeeUpdated":
            changes.append(lib.Change(t, v, "fee", fee_bps=e["new_fee_bps"], order=order + (0,)))
        else:
            if int(e["previous"], 16) == 0:
                constructor[v] = (e["next"], t, e["block"])
            changes.append(lib.Change(t, v, "governor", governor=e["next"], order=order + (0,)))
    unfunded = sorted(set(funding_at) - funded)

    # A withdrawal's receiver holds for its sender if the sender is its only source and it has no planned deposit.
    senders = defaultdict(set)
    for e in eth["events"]:
        if e["event"] == "Withdraw" and e["delegator"] != e["caller"]:
            senders[e["delegator"]].add(e["caller"])
    planners = {d for owners in pending.values() for d in owners}
    links = {r: next(iter(s)) for r, s in senders.items() if len(s) == 1 and r not in planners}

    replay_changes, counted_pending, planned_rows = changes, pending, []
    if args.prefunding != "full":
        scope, window = PREFUNDING[args.prefunding]
        counted_pending, replay_changes, planned_rows = lib.keep_planned(
            changes, pending, min(as_of + 1, q.end), window, scope, set(signing), links, reserve_credits)

    setups = {
        v: lib.VaultSetup(
            governor=listed[v]["governor"].lower(),
            fallback_fee=Decimal(listed[v]["commission_rate"]),
            earns_from=signing[v]["earns"] if v in signing else None,
            pending=dict(counted_pending[v]) if v in roster else {},
        )
        for v in program
    }
    accrued = lib.replay(q, setups, replay_changes, as_of)
    projected = lib.replay(q, setups, replay_changes, q.end)
    for (v, g) in payees:
        if v not in projected.vaults or g not in projected.vaults[v].governor_fees:
            raise SystemExit(f"{args.governor_payees}: {g} earned no fee in {v} this quarter")

    # ---- Checks ----------------------------------------------------------------------------
    checks = {}
    def credits(last_block: int) -> dict[tuple[str, str], int]:
        out = defaultdict(int)
        for e in eth["events"]:
            if e["block"] > last_block:
                break
            if e["event"] == "Deposit":
                out[(e["vault"], e["delegator"])] += int(e["assets"])
            elif e["event"] == "Withdraw":
                out[(e["vault"], e["caller"])] -= int(e["assets"])
        return out

    anchor = credits(ANCHOR_BLOCK)
    audit_positions = {(r["vault_address"].lower(), r["delegator_address"].lower()): int(r["credited_deposit_atto"]) for r in positions}
    by_vault = defaultdict(int)
    for (v, _), x in anchor.items():
        by_vault[v] += x
    checks["anchor_positions_match_audit"] = {k: x for k, x in anchor.items() if x} == {k: x for k, x in audit_positions.items() if x}
    checks["anchor_vault_totals_match_audit"] = all(by_vault[v["vault_address"].lower()] == int(v["credited_deposit_atto"])
                                                     for v in principal["vaults"])
    checks["anchor_positions_compared"] = len(audit_positions)

    now_credit = credits(eth["block"]["number"])
    mismatched_balances, custody_excess = [], {}
    for v in sorted(deployed):
        st = eth["state"][v]
        for owner, raw in st["balances"].items():
            if now_credit[(v, owner)] != int(raw):
                mismatched_balances.append([v, owner, str(now_credit[(v, owner)]), raw])
        result = accrued.vaults.get(v)
        if result is not None:
            if result.governor != st["governor"].lower() or result.fee_bps != st["fee_bps"]:
                mismatched_balances.append([v, "governor/fee", f"{result.governor}/{result.fee_bps}", f"{st['governor']}/{st['fee_bps']}"])
            excess = int(st["custody_atto"]) - result.credited
            if excess:
                custody_excess[v] = excess
    checks["balances_governors_fees_match_chain"] = not mismatched_balances
    checks["balance_mismatches"] = mismatched_balances[:20]
    checks["balances_compared"] = sum(len(eth["state"][v]["balances"]) for v in deployed)
    checks["custody_not_credited_atto"] = {v: str(x) for v, x in custody_excess.items()}
    checks["constructor_governor_matches_catalog"] = all(constructor[v][0] == listed[v]["governor"].lower() for v in constructor)
    checks["plan_rows"] = len(plans["rows"])
    checks["plan_rows_funded_by_snapshot"] = len(funded)
    checks["plan_rows_not_found"] = [list(k) for k in unfunded]
    checks["awaiting_funding_at_snapshot_atto"] = str(sum(r.pending for r in accrued.vaults.values()))
    for name, res in (("accrued", accrued), ("projected", projected)):
        spent = sum((r.allocation for r in res.vaults.values()), Decimal(0)) + res.reserved
        split = max((abs(sum(r.governor_fees.values(), Decimal(0)) + r.depositors - r.allocation) for r in res.vaults.values()), default=0)
        paid = max((abs(sum(r.paid.values(), Decimal(0)) - r.depositors) for r in res.vaults.values()), default=0)
        checks[f"{name}_budget_conserved"] = abs(spent - res.budget) < Decimal("1e-30")
        checks[f"{name}_split_conserved"] = split < Decimal("1e-30") and paid < Decimal("1e-30")
    failed = [k for k in ("anchor_positions_match_audit", "anchor_vault_totals_match_audit", "balances_governors_fees_match_chain",
                          "constructor_governor_matches_catalog", "accrued_budget_conserved", "projected_budget_conserved",
                          "accrued_split_conserved", "projected_split_conserved") if not checks[k]]

    # ---- Outputs ---------------------------------------------------------------------------
    args.out.mkdir(parents=True, exist_ok=True)
    total_w = accrued.total_weight
    rows = []
    for v in program:
        a, pr, entry = accrued.vaults[v], projected.vaults[v], listed[v]
        sig = signing.get(v)
        share = a.weight / total_w if total_w else Decimal(0)
        rate = lib.QUARTER_USDT * share
        holders = sum(1 for x in a.held.values() if x > 0)
        if a.eligible:
            reason = ""
        elif v not in deployed:
            reason = "not deployed"
        elif v not in has_agreement:
            reason = "no governors.country agreement"
        else:
            reason = "agreement not signed"
        rows.append({
            "vault": v, "name": entry["name"], "validator": entry["validator"].lower(),
            "in_design_roster": v in roster, "deployed_utc": utc(constructor.get(v, (None, None))[1]),
            "eligible": a.eligible, "not_eligible_reason": reason,
            "first_signed_utc": utc(sig["first"]) if sig else "", "earns_from_utc": utc(sig["earns"]) if sig else "",
            "signature_source": sig["source"] if sig else "",
            "signed_agreement_id": sig["agreement"] if sig else "",
            "agreement_in_saved_governors_country_lists": ("yes" if sig["agreement"] in published else "no") if sig else "",
            "governor_now": a.governor, "fee_now_pct": pct(a.fee), "fee_source": "vault setting" if a.fee_bps else "cutoff commission",
            "starting_deposit_one": one_text(starting.get(v, 0)), "deposits_now_one": one_text(a.deposits),
            "credited_now_one": one_text(a.credited), "awaiting_funding_now_one": one_text(a.pending), "depositors_now": holders,
            "weight_now": str(a.weight.quantize(Decimal("0.000001"))), "share_now_pct": pct(share),
            "rate_usdt_per_quarter_now": usdt(rate),
            "depositors_usdt_per_1m_one_per_quarter_now": usdt((1 - a.fee) * rate * lib.ATTO * 10**6 / a.deposits) if a.deposits and a.eligible else "",
            "accrued_usdt": usdt(a.allocation), "accrued_governor_usdt": usdt(sum(a.governor_fees.values(), Decimal(0))),
            "accrued_depositors_usdt": usdt(a.depositors),
            "projected_usdt": usdt(pr.allocation), "projected_governor_usdt": usdt(sum(pr.governor_fees.values(), Decimal(0))),
            "projected_depositors_usdt": usdt(pr.depositors),
            "_projected": pr.allocation,
        })
    rows.sort(key=lambda r: (-r["_projected"], r["name"]))
    header = [k for k in rows[0] if not k.startswith("_")]
    write_csv(args.out / "vaults.csv", ["rank"] + header, [[i + 1] + [r[k] for k in header] for i, r in enumerate(rows)])

    gov_rows = []
    for v in program:
        a, pr = accrued.vaults[v], projected.vaults[v]
        for g in sorted(set(a.governor_fees) | set(pr.governor_fees)):
            gov_rows.append([v, listed[v]["name"], g, g == pr.governor, usdt(a.governor_fees.get(g, Decimal(0))),
                             usdt(pr.governor_fees.get(g, Decimal(0))), payees.get((v, g), g)])
    gov_rows.sort(key=lambda r: -Decimal(r[5]))
    write_csv(args.out / "governors.csv", ["vault", "name", "governor", "current_governor", "accrued_fee_usdt", "projected_fee_usdt",
                                           "paid_to"], gov_rows)

    dep_rows = []
    per_address = defaultdict(lambda: {"gov_a": Decimal(0), "gov_p": Decimal(0), "dep_a": Decimal(0), "dep_p": Decimal(0), "as_dep": set(), "as_gov": set()})
    for v in program:
        a, pr = accrued.vaults[v], projected.vaults[v]
        for owner in sorted(set(a.paid) | set(pr.paid)):
            held = a.held.get(owner, 0)
            dep_rows.append([v, listed[v]["name"], owner, one_text(held), pct(Decimal(held) / a.deposits) if a.deposits else "0",
                             usdt(a.paid.get(owner, Decimal(0))), usdt(pr.paid.get(owner, Decimal(0)))])
            per_address[owner]["dep_a"] += a.paid.get(owner, Decimal(0))
            per_address[owner]["dep_p"] += pr.paid.get(owner, Decimal(0))
            per_address[owner]["as_dep"].add(v)
        for g in set(a.governor_fees) | set(pr.governor_fees):
            payee = payees.get((v, g), g)
            per_address[payee]["gov_a"] += a.governor_fees.get(g, Decimal(0))
            per_address[payee]["gov_p"] += pr.governor_fees.get(g, Decimal(0))
            per_address[payee]["as_gov"].add(v)
    dep_rows.sort(key=lambda r: -Decimal(r[6]))
    write_csv(args.out / "depositors.csv", ["vault", "name", "depositor", "deposit_now_one", "share_of_vault_now_pct",
                                            "accrued_usdt", "projected_usdt"], dep_rows)
    pay_rows = []
    owed = {addr: x["gov_p"] + x["dep_p"] for addr, x in per_address.items()}
    for addr, x in per_address.items():
        pay_rows.append([addr, usdt(x["gov_a"]), usdt(x["dep_a"]), usdt(x["gov_a"] + x["dep_a"]),
                         usdt(x["gov_p"]), usdt(x["dep_p"]), usdt(owed[addr]), f"{payout(owed[addr]):.2f}",
                         len(x["as_gov"]), len(x["as_dep"])])
    pay_rows.sort(key=lambda r: -Decimal(r[6]))
    write_csv(args.out / "payouts.csv", ["address", "accrued_governor_usdt", "accrued_depositor_usdt", "accrued_total_usdt",
                                         "projected_governor_usdt", "projected_depositor_usdt", "projected_total_usdt",
                                         "projected_payout_usdt", "vaults_as_governor", "vaults_as_depositor"], pay_rows)
    below = [t for t in owed.values() if 0 < t and payout(t) == 0]
    paid = sum((payout(t) for t in owed.values()), Decimal(0))
    owed_total = sum(owed.values(), Decimal(0))
    write_csv(args.out / "timeline.csv", ["time_utc", "unix", "total_weight", "eligible_vaults", "eligible_deposits_one",
                                          "governor_pct", "distributed_usdt", "reserved_usdt"],
              [[utc(s["time"]), s["time"], str(s["total_weight"].quantize(Decimal("0.000001"))), s["eligible_vaults"],
                one_text(s["eligible_deposits_atto"]), pct(s["governor_fraction"]), usdt(s["distributed"]), usdt(s["reserved"])]
               for s in accrued.timeline])

    if planned_rows:
        write_csv(args.out / "planned-kept.csv",
                  ["vault", "name", "delegator", "planned_one", "funded_utc", "kept_in_vault_one", "kept_in_program_one",
                   "counted_before_funding_one"],
                  [[r["vault"], listed[r["vault"]]["name"], r["delegator"], one_text(r["planned"]), utc(r["funded"]),
                    one_text(r["in_vault"]), one_text(r["in_program"]) if "in_program" in r else "", one_text(r["counted"])]
                   for r in planned_rows])

    def totals(res):
        return {
            "budget_usdt": usdt(res.budget),
            "allocated_usdt": usdt(sum((r.allocation for r in res.vaults.values()), Decimal(0))),
            "governors_usdt": usdt(sum((sum(r.governor_fees.values(), Decimal(0)) for r in res.vaults.values()), Decimal(0))),
            "depositors_usdt": usdt(sum((r.depositors for r in res.vaults.values()), Decimal(0))),
            "reserved_usdt": usdt(res.reserved),
        }

    eligible_rows = [r for r in rows if r["eligible"]]
    per_million = [float(r["depositors_usdt_per_1m_one_per_quarter_now"]) for r in eligible_rows if r["depositors_usdt_per_1m_one_per_quarter_now"]]
    summary = {
        "schema": "smooth-epos-quarter-compensation/v1",
        "status": "complete quarter (before settlement rounding)" if complete else
                  "preliminary: the quarter has not ended; projected figures assume the snapshot's state holds to the end",
        "quarter": {"number": q.number, "start_utc": utc(q.start), "end_utc": utc(q.end), "budget_usdt": str(lib.QUARTER_USDT)},
        "as_of": {"ethereum_block": eth["block"]["number"], "ethereum_block_hash": eth["block"]["hash"], "time_utc": utc(as_of),
                  "base_block": base["block"]["number"], "base_time_utc": utc(base["block"]["timestamp"]),
                  "elapsed_fraction": str(Decimal(as_of - q.start) / q.length), "rpc_hosts": [eth["rpc_host"], base["rpc_host"]]},
        "rule": {"weight": "w = S / sqrt(S + H)", "H_one": str(lib.REFERENCE_ONE), "program": args.program,
                 "signing_grace_end_utc": utc(lib.SIGNING_GRACE_END), "prefunding": args.prefunding,
                 "planned_counted_before_funding_one": one_text(sum(sum(o.values()) for o in counted_pending.values())),
                 "planned_one": one_text(sum(sum(o.values()) for o in pending.values())),
                 **({"transit_days": TRANSIT // DAY, "linked_receivers": len(links)}
                    if args.prefunding.startswith("kept-in-program") else {})},
        "counts": {
            "program_vaults": len(program), "deployed_vaults": len(deployed), "design_roster_vaults": len(roster),
            "eligible_vaults_now": len(eligible_rows),
            "eligible_from_program_start": sum(1 for r in eligible_rows if r["earns_from_utc"] == utc(lib.PROGRAM_START)),
            "late_signers": sum(1 for r in eligible_rows if r["earns_from_utc"] != utc(lib.PROGRAM_START)),
            "signed_agreement_not_in_saved_governors_country_lists": [
                r["name"] for r in eligible_rows if r["agreement_in_saved_governors_country_lists"] == "no"],
            "not_eligible": {reason: sum(1 for r in rows if r["not_eligible_reason"] == reason)
                             for reason in sorted({r["not_eligible_reason"] for r in rows if r["not_eligible_reason"]})},
            "governor_addresses_paid": sum(1 for x in per_address.values() if x["gov_p"] > 0),
            "depositor_positions_paid": sum(1 for r in dep_rows if Decimal(r[6]) > 0),
            "addresses_paid": sum(1 for r in pay_rows if Decimal(r[6]) > 0),
            "vault_events": len(eth["events"]),
        },
        "accrued": totals(accrued),
        "projected": totals(projected),
        "payout_projected": {
            "rule": f"per address, rounded down to {PAYOUT_STEP} USDT; under {PAYOUT_MINIMUM} USDT not paid; nothing carried over",
            "addresses_paid": sum(1 for t in owed.values() if payout(t) > 0),
            "paid_usdt": f"{paid:.2f}",
            "below_minimum_addresses": len(below),
            "below_minimum_usdt": usdt(sum(below, Decimal(0))),
            "rounding_usdt": usdt(owed_total - paid - sum(below, Decimal(0))),
            "unpaid_usdt": usdt(lib.QUARTER_USDT - paid),
        },
        "deposits_now": {
            "eligible_one": one_text(sum(projected.vaults[r["vault"]].deposits for r in eligible_rows)),
            "all_program_one": one_text(sum(projected.vaults[v].deposits for v in program)),
        },
        "distribution_projected": {
            "per_vault_usdt": distribution([float(r["_projected"]) for r in eligible_rows]),
            "per_address_total_usdt": distribution([float(r[6]) for r in pay_rows]),
            "per_depositor_position_usdt": distribution([float(r[6]) for r in dep_rows]),
            "per_governor_address_usdt": distribution([float(x["gov_p"]) for x in per_address.values()]),
            "depositors_usdt_per_1m_one_per_quarter_now": {
                "min": round(min(per_million), 4), "median": round(statistics.median(per_million), 4), "max": round(max(per_million), 4),
            } if per_million else {},
        },
        "checks": checks,
        "failed_checks": failed,
        "governor_payees": payees_meta,
        "inputs_sha256": inputs_sha,
        "chain_sha256": chain_sha,
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({"as_of": summary["as_of"]["time_utc"], "eligible": len(eligible_rows), "accrued": summary["accrued"],
                      "projected": summary["projected"], "failed_checks": failed}, indent=1))
    if failed:
        raise SystemExit(f"checks failed: {failed}")


if __name__ == "__main__":
    main()
