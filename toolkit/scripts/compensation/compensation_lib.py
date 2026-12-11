#!/usr/bin/env python3
"""Smooth EPoS governor and depositor compensation for one quarter.

Design: the governor workspace's `output/smooth-epos-compensation-2026-11-04/README.md`
(the four-quarter, 1,372,000 USDT program with w = S / sqrt(S + H), H = 50,000,000 ONE).
The same rules drive the claim portal's live estimate
(`harmony-claim-portal/frontend/src/vault/compensation.ts`).

Each quarter's 343,000 USDT accrues evenly over time. Within a period between changes,
an eligible vault earns its share of total eligible weight; its governor takes the fee
fraction and depositors share the rest in proportion to their counted deposits.

The replay settles lazily instead of looping over every vault and depositor at every
change: R is the cumulative budget per unit of weight, a vault earns w * dR while its
weight is constant, and each vault keeps a depositor index (depositor USDT per atto-ONE
of counted deposit) that a depositor's balance multiplies while it is constant.

Settlement rules (certified square-root bounds, micro-USDT floors, carries) are out of
scope; amounts are Decimals at 60 significant digits. Standard library only.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, localcontext

PRECISION = 60
ATTO = 10**18
QUARTER_USDT = Decimal(343_000)
REFERENCE_ONE = Decimal(50_000_000)


def utc_seconds(year: int, month: int, day: int, hour: int = 0) -> int:
    return calendar.timegm((year, month, day, hour, 0, 0))


PROGRAM_START = utc_seconds(2026, 9, 10, 14)
# Signatures before this instant (through 2026-10-01 UTC) earn from the program start.
SIGNING_GRACE_END = utc_seconds(2026, 10, 2)
# ONE withdrawn and deposited again into a signed vault within this long counts as kept.
TRANSIT = 7 * 86_400


@dataclass(frozen=True)
class Quarter:
    number: int
    start: int  # included
    end: int  # excluded

    @property
    def length(self) -> int:
        return self.end - self.start


QUARTERS = (
    Quarter(1, PROGRAM_START, utc_seconds(2026, 12, 10, 14)),
    Quarter(2, utc_seconds(2026, 12, 10, 14), utc_seconds(2027, 3, 10, 14)),
    Quarter(3, utc_seconds(2027, 3, 10, 14), utc_seconds(2027, 6, 10, 14)),
    Quarter(4, utc_seconds(2027, 6, 10, 14), utc_seconds(2027, 9, 10, 14)),
)


def quarter(number: int) -> Quarter:
    return QUARTERS[number - 1]


def earns_from(first_signed: int) -> int:
    return PROGRAM_START if first_signed < SIGNING_GRACE_END else first_signed


def one(atto: int) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = PRECISION
        return Decimal(atto) / ATTO


def weight(atto: int) -> Decimal:
    """w = S / sqrt(S + H), with S in ONE; 0 for an empty vault."""
    if atto <= 0:
        return Decimal(0)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        s = Decimal(atto) / ATTO
        return s / (s + REFERENCE_ONE).sqrt()


def fee_fraction(fee_bps: int, commission_rate: str) -> Decimal:
    """Nonzero on-chain fee in basis points, else the validator's Harmony commission at the cutoff."""
    return Decimal(fee_bps) / 10_000 if fee_bps > 0 else Decimal(commission_rate)


@dataclass(frozen=True)
class Change:
    """One state change, applied at `time`; `order` keeps chain order within a timestamp.

    kinds: `credit` and `debit` (owner, amount), `fund` (a planned starting deposit of owner
    replaced by its reserve credit), `fee` (fee_bps), `governor` (governor).
    """
    time: int
    vault: str
    kind: str
    owner: str = ""
    amount: int = 0
    fee_bps: int = 0
    governor: str = ""
    order: tuple = ()


def lowest(seq: list[Change], start: int, stop: int, skip: dict | None = None) -> int:
    """Lowest running credited balance after each timestamp in [start, stop); `skip` amounts are left out."""
    balance, low, i = 0, None, 0
    while i < len(seq) and seq[i].time < stop:
        t = seq[i].time
        while i < len(seq) and seq[i].time == t:
            c = seq[i]
            amount = c.amount - (skip or {}).get(c, 0)
            balance += amount if c.kind == "credit" else -amount if c.kind == "debit" else 0
            i += 1
        if t >= start:
            low = balance if low is None else min(low, balance)
    return max(low or 0, 0)


def in_transit(seq: list[Change], reserve_credits: set) -> dict:
    """Withdrawals deposited again within TRANSIT: change -> amount to leave out of the running balance."""
    skip = defaultdict(int)
    credits = [c for c in seq if c.kind == "credit" and c not in reserve_credits]
    left = {c: c.amount for c in credits}
    for d in (c for c in seq if c.kind == "debit"):
        need = d.amount
        for c in credits:
            if need == 0 or c.time > d.time + TRANSIT:
                break
            if left[c] and (c.time, c.order) > (d.time, d.order):
                m = min(need, left[c])
                left[c] -= m
                need -= m
                skip[c] += m
                skip[d] += m
    return skip


def keep_planned(changes: list[Change], pending: dict, end: int, window: int = 0, scope: str = "program",
                 signed: set | None = None, links: dict | None = None,
                 reserve_credits: set | None = None) -> tuple[dict, list[Change], list[dict]]:
    """Planned deposits capped at what each delegator kept after funding, the matching funding changes, and the details.

    `pending` is vault -> delegator -> planned starting deposit, and each `fund` change marks the
    reserve credit that funds part of one. The cap is the lowest credited balance the delegator
    held in the vault from the funding of its last planned row until `end` (exclusive), or for
    `window` seconds after funding when `window` is nonzero. With `scope` "program", what the
    delegator and its `links` (receiver -> sender) kept across the `signed` vaults beyond those
    in-vault caps tops up the vaults it left, in proportion to what each is short; ONE withdrawn
    and credited again (other than by the reserve) within TRANSIT counts as held. A planned
    deposit not funded yet keeps its full amount, and none counts more than planned.
    """
    ordered = sorted(changes, key=lambda c: (c.time, c.order))
    moves = defaultdict(list)
    for c in ordered:
        if c.kind in ("credit", "debit", "fund"):
            moves[(c.vault, c.owner)].append(c)
    kept = defaultdict(dict)
    detail = {}
    for v, owners in pending.items():
        for owner, planned in owners.items():
            seq = moves[(v, owner)]
            funded = [c.time for c in seq if c.kind == "fund"]
            if not funded:
                kept[v][owner] = planned
                detail[(v, owner)] = {"planned": planned, "funded": None, "in_vault": planned, "counted": planned}
                continue
            start = max(funded)
            stop = min(end, start + window) if window else end
            kept[v][owner] = min(planned, lowest(seq, start, stop))
            detail[(v, owner)] = {"planned": planned, "funded": start, "in_vault": kept[v][owner], "counted": kept[v][owner]}

    if scope == "program":
        by_holder = defaultdict(list)
        for (v, owner) in detail:
            by_holder[owner].append(v)
        holders = defaultdict(set)
        for receiver, sender in (links or {}).items():
            holders[sender].add(receiver)
        held = defaultdict(list)
        for c in ordered:
            if c.kind in ("credit", "debit") and c.vault in (signed or set()):
                held[c.owner].append(c)
        for owner, planned_vaults in by_holder.items():
            funded = [detail[(v, owner)]["funded"] for v in planned_vaults if detail[(v, owner)]["funded"] is not None]
            if not funded:
                continue
            start = max(funded)
            stop = min(end, start + window) if window else end
            seq = sorted((c for a in {owner} | holders[owner] for c in held[a]), key=lambda c: (c.time, c.order))
            in_program = lowest(seq, start, stop, in_transit(seq, reserve_credits or set()))
            own = [v for v in planned_vaults if v in (signed or set())]
            short = {v: detail[(v, owner)]["planned"] - kept[v][owner] for v in own}
            extra = in_program - sum(kept[v][owner] for v in own)
            total_short = sum(short.values())
            for v in own:
                detail[(v, owner)]["in_program"] = in_program
                if extra > 0 and total_short and short[v]:
                    kept[v][owner] += min(short[v], extra * short[v] // total_short)
                    detail[(v, owner)]["counted"] = kept[v][owner]

    left = {(v, o): x for v, owners in kept.items() for o, x in owners.items()}
    out = []
    for c in ordered:
        if c.kind == "fund":
            part = min(c.amount, left[(c.vault, c.owner)])
            left[(c.vault, c.owner)] -= part
            if part:
                out.append(Change(c.time, c.vault, "fund", owner=c.owner, amount=part, order=c.order))
        else:
            out.append(c)
    rows = [{"vault": v, "delegator": o, **d} for (v, o), d in sorted(detail.items())]
    return kept, out, rows


@dataclass
class VaultSetup:
    governor: str  # governs until the first governor change (the deployment's)
    fallback_fee: Decimal  # applies while feeBps is 0 and before deployment
    earns_from: int | None  # None: no signed agreement
    pending: dict[str, int] = field(default_factory=dict)  # planned starting deposits, counted from the start


class _Vault:
    def __init__(self, setup: VaultSetup):
        self.setup = setup
        self.credited: dict[str, int] = defaultdict(int)
        self.pending: dict[str, int] = defaultdict(int, setup.pending)
        self.deposits = sum(setup.pending.values())
        self.fee_bps = 0
        self.governor = setup.governor.lower()
        self.eligible = False
        self.w = Decimal(0)
        self.r_last = Decimal(0)
        self.index = Decimal(0)
        self.owner_index: dict[str, Decimal] = defaultdict(Decimal)
        self.paid: dict[str, Decimal] = defaultdict(Decimal)
        self.allocation = Decimal(0)
        self.depositors = Decimal(0)
        self.fees: dict[str, Decimal] = defaultdict(Decimal)

    @property
    def fee(self) -> Decimal:
        return Decimal(self.fee_bps) / 10_000 if self.fee_bps > 0 else self.setup.fallback_fee

    def counted(self, owner: str) -> int:
        return self.credited.get(owner, 0) + self.pending.get(owner, 0)

    def settle(self, r: Decimal) -> None:
        if self.w > 0 and r != self.r_last:
            allocation = self.w * (r - self.r_last)
            fee = self.fee
            self.allocation += allocation
            self.fees[self.governor] += fee * allocation
            part = (1 - fee) * allocation
            self.depositors += part
            self.index += part / self.deposits
        self.r_last = r

    def settle_owner(self, owner: str) -> None:
        held = self.counted(owner)
        if held:
            self.paid[owner] += held * (self.index - self.owner_index[owner])
        self.owner_index[owner] = self.index

    def apply(self, c: Change) -> None:
        if c.kind in ("credit", "debit", "fund"):
            self.settle_owner(c.owner)
        if c.kind == "credit":
            self.credited[c.owner] += c.amount
            self.deposits += c.amount
        elif c.kind == "debit":
            self.credited[c.owner] -= c.amount
            self.deposits -= c.amount
            if self.credited[c.owner] < 0:
                raise ValueError(f"{c.vault}: {c.owner} withdrew more than its credit at {c.time}")
        elif c.kind == "fund":
            if self.pending.get(c.owner, 0) < c.amount:
                raise ValueError(f"{c.vault}: funding of {c.owner} at {c.time} exceeds its planned deposit")
            self.pending[c.owner] -= c.amount
            self.deposits -= c.amount
        elif c.kind == "fee":
            self.fee_bps = c.fee_bps
        elif c.kind == "governor":
            self.governor = c.governor.lower()
        else:
            raise ValueError(f"unknown change kind {c.kind!r}")

    def reweigh(self, t: int) -> None:
        start = self.setup.earns_from
        self.eligible = start is not None and start <= t
        self.w = weight(self.deposits) if self.eligible else Decimal(0)


@dataclass
class VaultResult:
    allocation: Decimal
    governor_fees: dict[str, Decimal]
    depositors: Decimal
    paid: dict[str, Decimal]  # depositor -> payment
    held: dict[str, int]  # depositor -> counted deposit at the end, atto
    credited: int
    pending: int
    deposits: int
    weight: Decimal
    eligible: bool
    fee: Decimal
    fee_bps: int
    governor: str


@dataclass
class QuarterResult:
    quarter: Quarter
    start: int
    end: int
    budget: Decimal  # the quarter's budget for [start, end)
    reserved: Decimal  # budget of periods without eligible weight
    total_weight: Decimal  # at the end
    vaults: dict[str, VaultResult]
    timeline: list[dict]


def replay(q: Quarter, setups: dict[str, VaultSetup], changes: list[Change], until: int) -> QuarterResult:
    """Accrue quarter `q` over [q.start, min(until, q.end)).

    Changes before the quarter set the starting state; changes at or after the end are
    ignored, as are changes in vaults without a setup. Changes with the same timestamp
    apply together, then the updated state holds for the following period.
    """
    with localcontext() as ctx:
        ctx.prec = PRECISION
        start, end = q.start, max(q.start, min(until, q.end))
        vaults = {v: _Vault(s) for v, s in setups.items()}
        relevant = sorted((c for c in changes if c.vault in vaults and c.time < end), key=lambda c: (c.time, c.order))
        times = defaultdict(list)
        for c in relevant:
            times[max(c.time, start)].append(c)
        for v, s in setups.items():
            if s.earns_from is not None and start < s.earns_from < end:
                times.setdefault(s.earns_from, [])
        for v in vaults.values():
            v.reweigh(start)

        r = Decimal(0)
        distributed = Decimal(0)
        reserved = Decimal(0)
        now = start
        total = sum((v.w for v in vaults.values()), Decimal(0))
        timeline = []

        def snapshot(t: int) -> None:
            eligible = [v for v in vaults.values() if v.eligible]
            timeline.append({
                "time": t,
                "total_weight": total,
                "eligible_vaults": len(eligible),
                "eligible_deposits_atto": sum(v.deposits for v in eligible),
                "governor_fraction": sum((v.fee * v.w for v in eligible), Decimal(0)) / total if total else Decimal(0),
                "distributed": distributed,
                "reserved": reserved,
            })

        snapshot(start)
        for t in sorted(times) + [end]:
            if t > now:
                budget = QUARTER_USDT * (t - now) / q.length
                if total > 0:
                    r += budget / total
                    distributed += budget
                else:
                    reserved += budget
                now = t
            if t >= end:
                break
            touched = set()
            for c in times[t]:
                vault = vaults[c.vault]
                if c.vault not in touched:
                    vault.settle(r)
                    touched.add(c.vault)
                vault.apply(c)
            for key, vault in vaults.items():
                if vault.setup.earns_from == t and key not in touched:
                    vault.settle(r)
                    touched.add(key)
            for key in touched:
                vaults[key].reweigh(t)
            total = sum((v.w for v in vaults.values()), Decimal(0))
            snapshot(t)

        results = {}
        for key, vault in vaults.items():
            vault.settle(r)
            for owner in set(vault.credited) | set(vault.pending) | set(vault.owner_index):
                vault.settle_owner(owner)
            held = {o: vault.counted(o) for o in set(vault.credited) | set(vault.pending) if vault.counted(o)}
            results[key] = VaultResult(
                allocation=vault.allocation,
                governor_fees=dict(vault.fees),
                depositors=vault.depositors,
                paid={o: p for o, p in vault.paid.items() if p},
                held=held,
                credited=sum(vault.credited.values()),
                pending=sum(vault.pending.values()),
                deposits=vault.deposits,
                weight=vault.w,
                eligible=vault.eligible,
                fee=vault.fee,
                fee_bps=vault.fee_bps,
                governor=vault.governor,
            )
        snapshot(end)
        return QuarterResult(q, start, end, QUARTER_USDT * (end - start) / q.length, reserved, total, results, timeline)
