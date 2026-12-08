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
