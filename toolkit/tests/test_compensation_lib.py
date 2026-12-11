import sys
import unittest
from decimal import Decimal, localcontext
from pathlib import Path

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "toolkit" / "scripts" / "compensation"))
import compensation_lib as lib  # noqa: E402

Q1 = lib.quarter(1)
MID = Q1.start + Q1.length // 2
M = 10**6 * lib.ATTO
GOV = "0x" + "aa" * 20
GOV2 = "0x" + "ab" * 20
ALICE = "0x" + "01" * 20
BOB = "0x" + "02" * 20
VA = "0x" + "a1" * 20
VB = "0x" + "b1" * 20


def deposit_for_weight(w):
    """Atto-ONE whose weight is w: the positive root of S^2 - w^2 S - w^2 H = 0."""
    with localcontext() as ctx:
        ctx.prec = 60
        w = Decimal(w)
        s = (w * w + (w**4 + 4 * w * w * lib.REFERENCE_ONE).sqrt()) / 2
        return int(s * lib.ATTO)


def setup(earns=lib.PROGRAM_START, fee="0.05", pending=None, governor=GOV):
    return lib.VaultSetup(governor=governor, fallback_fee=Decimal(fee), earns_from=earns, pending=pending or {})


def credit(vault, owner, amount, time, n=0):
    return lib.Change(time, vault, "credit", owner=owner, amount=amount, order=(n,))


def debit(vault, owner, amount, time, n=0):
    return lib.Change(time, vault, "debit", owner=owner, amount=amount, order=(n,))


def full(setups, changes, until=Q1.end):
    return lib.replay(Q1, setups, changes, until)


class DesignValues(unittest.TestCase):
    def test_weight_ratio_at_reference(self):
        self.assertAlmostEqual(float(lib.weight(100 * M) / lib.weight(10 * M)), 6.3246, places=4)

    def test_keeping_ten_percent_of_the_largest_start(self):
        start = 212_425_301_338958800016000000
        self.assertAlmostEqual(float(lib.weight(start // 10) / lib.weight(start)), 0.191926, places=6)

    def test_two_then_four_percent_earns_10290(self):
        others = deposit_for_weight(980)
        a1, a2 = deposit_for_weight(20), deposit_for_weight(Decimal(980) * 4 / 96)
        changes = [credit(VB, BOB, others, Q1.start), credit(VA, ALICE, a1, Q1.start),
                   credit(VA, ALICE, a2 - a1, MID)]
        got = full({VA: setup(), VB: setup()}, changes)
        self.assertAlmostEqual(float(got.vaults[VA].allocation), 10_290, places=6)

    def test_fee_split_and_depositor_share(self):
        changes = [credit(VA, ALICE, 10 * M, Q1.start), credit(VA, BOB, 90 * M, Q1.start, 1)]
        got = full({VA: setup(fee="0.05")}, changes).vaults[VA]
        self.assertAlmostEqual(float(got.allocation), 343_000, places=9)
        self.assertAlmostEqual(float(got.governor_fees[GOV]), 17_150, places=9)
        self.assertAlmostEqual(float(got.depositors), 325_850, places=9)
        self.assertAlmostEqual(float(got.paid[ALICE]), 32_585, places=9)


class Eligibility(unittest.TestCase):
    def test_grace_boundary(self):
        self.assertEqual(lib.SIGNING_GRACE_END, lib.utc_seconds(2026, 10, 2))
        self.assertEqual(lib.earns_from(lib.SIGNING_GRACE_END - 1), lib.PROGRAM_START)
        self.assertEqual(lib.earns_from(lib.SIGNING_GRACE_END), lib.SIGNING_GRACE_END)

    def test_late_signer_earns_from_its_signature(self):
        changes = [credit(VA, ALICE, 10 * M, Q1.start), credit(VB, BOB, 10 * M, Q1.start)]
        got = full({VA: setup(), VB: setup(earns=MID)}, changes)
        self.assertAlmostEqual(float(got.vaults[VA].allocation), 257_250, places=6)
        self.assertAlmostEqual(float(got.vaults[VB].allocation), 85_750, places=6)

    def test_unsigned_vault_and_zero_total_weight(self):
        changes = [credit(VA, ALICE, 10 * M, Q1.start), credit(VB, BOB, 10 * M, Q1.start)]
        got = full({VA: setup(earns=MID), VB: setup(earns=None)}, changes)
        self.assertAlmostEqual(float(got.reserved), 171_500, places=6)
        self.assertAlmostEqual(float(got.vaults[VA].allocation), 171_500, places=6)
        self.assertEqual(got.vaults[VB].allocation, 0)


class Periods(unittest.TestCase):
    def test_half_open_quarter(self):
        changes = [credit(VA, ALICE, 10 * M, Q1.start), credit(VB, BOB, 10 * M, Q1.end)]
        got = full({VA: setup(), VB: setup()}, changes)
        self.assertAlmostEqual(float(got.vaults[VA].allocation), 343_000, places=6)
        self.assertEqual(got.vaults[VB].allocation, 0)

    def test_same_timestamp_changes_apply_together(self):
        base = [credit(VA, ALICE, 10 * M, Q1.start), credit(VB, BOB, 30 * M, Q1.start)]
        churn = [debit(VA, ALICE, 10 * M, MID, 1), credit(VA, ALICE, 10 * M, MID, 2)]
        plain = full({VA: setup(), VB: setup()}, base).vaults[VA].allocation
        churned = full({VA: setup(), VB: setup()}, base + churn).vaults[VA].allocation
        self.assertAlmostEqual(float(plain), float(churned), places=9)

    def test_partial_quarter_and_conservation(self):
        changes = [credit(VA, ALICE, 10 * M, Q1.start), credit(VB, BOB, 40 * M, Q1.start),
                   debit(VB, BOB, 35 * M, MID)]
        got = full({VA: setup(), VB: setup(earns=MID // 2 + Q1.start // 2)}, changes, until=MID + 1000)
        spent = sum(v.allocation for v in got.vaults.values()) + got.reserved
        self.assertAlmostEqual(float(spent), float(got.budget), places=9)
        for v in got.vaults.values():
            self.assertAlmostEqual(float(sum(v.governor_fees.values()) + v.depositors), float(v.allocation), places=9)
            self.assertAlmostEqual(float(sum(v.paid.values())), float(v.depositors), places=9)


class Fees(unittest.TestCase):
    def test_zero_fee_uses_the_commission_then_the_set_fee(self):
        changes = [credit(VA, ALICE, 10 * M, Q1.start), lib.Change(MID, VA, "fee", fee_bps=500)]
        got = full({VA: setup(fee="0.07")}, changes).vaults[VA]
        self.assertAlmostEqual(float(got.governor_fees[GOV]), 343_000 * (0.07 + 0.05) / 2, places=6)
        changes.append(lib.Change(MID + 10, VA, "fee", fee_bps=0))
        self.assertEqual(full({VA: setup(fee="0.07")}, changes).vaults[VA].fee, Decimal("0.07"))

    def test_governor_transfer_splits_fees_by_period(self):
        changes = [credit(VA, ALICE, 10 * M, Q1.start), lib.Change(MID, VA, "governor", governor=GOV2)]
        got = full({VA: setup(fee="0.1")}, changes).vaults[VA]
        self.assertAlmostEqual(float(got.governor_fees[GOV]), 17_150, places=6)
        self.assertAlmostEqual(float(got.governor_fees[GOV2]), 17_150, places=6)

    def test_governor_own_deposits_earn_the_depositor_part(self):
        changes = [credit(VA, GOV, 5 * M, Q1.start), credit(VA, ALICE, 5 * M, Q1.start, 1)]
        got = full({VA: setup(fee="0.1")}, changes).vaults[VA]
        self.assertAlmostEqual(float(got.governor_fees[GOV] + got.paid[GOV]), 34_300 + 154_350, places=6)


class PlannedDeposits(unittest.TestCase):
    def test_planned_deposits_earn_before_any_event(self):
        got = full({VA: setup(pending={ALICE: 10 * M}), VB: setup(pending={BOB: 10 * M})},
                   [credit(VB, BOB, M, MID)])
        self.assertEqual(got.reserved, 0)
        self.assertGreater(got.vaults[VB].allocation, got.vaults[VA].allocation)
        self.assertAlmostEqual(float(got.vaults[VA].allocation + got.vaults[VB].allocation), 343_000, places=6)

    def test_funding_replaces_the_planned_deposit(self):
        fund = [credit(VA, ALICE, 10 * M, MID, 1), lib.Change(MID, VA, "fund", owner=ALICE, amount=10 * M, order=(2,))]
        changes = [credit(VB, BOB, 10 * M, Q1.start)] + fund
        got = full({VA: setup(pending={ALICE: 10 * M}), VB: setup()}, changes)
        self.assertAlmostEqual(float(got.vaults[VA].allocation), 171_500, places=6)
        self.assertAlmostEqual(float(got.vaults[VA].paid[ALICE]), 0.95 * 171_500, places=6)
        self.assertEqual(got.vaults[VA].deposits, 10 * M)
        self.assertEqual(got.vaults[VA].pending, 0)

    def test_withdrawal_after_funding_lowers_the_weight(self):
        fund = [credit(VA, ALICE, 10 * M, Q1.start, 1), lib.Change(Q1.start, VA, "fund", owner=ALICE, amount=10 * M, order=(2,))]
        changes = fund + [debit(VA, ALICE, 10 * M, MID)]
        got = full({VA: setup(pending={ALICE: 10 * M})}, changes, until=Q1.end)
        self.assertAlmostEqual(float(got.reserved), 171_500, places=6)

    def test_overfunding_is_refused(self):
        changes = [lib.Change(MID, VA, "fund", owner=ALICE, amount=2 * M)]
        with self.assertRaises(ValueError):
            full({VA: setup(pending={ALICE: M})}, changes)


class KeptPlannedDeposits(unittest.TestCase):
    """The pre-funding rule: a planned deposit counts only up to what its delegator kept after funding."""

    F = Q1.start + 41 * 86_400
    END = Q1.end

    def funded(self, amount=10 * M, vault=VA, owner=ALICE):
        c = lib.Change(self.F, vault, "credit", owner=owner, amount=amount, order=(1, 0))
        return c, [c, lib.Change(self.F, vault, "fund", owner=owner, amount=amount, order=(1, 1))]

    def keep(self, extra, signed=(VA, VB), links=None, pending=None, window=0, scope="program", funded=True):
        reserve, changes = self.funded()
        if not funded:
            changes = []
        counted, out, rows = lib.keep_planned(changes + extra, pending or {VA: {ALICE: 10 * M}}, self.END, window, scope,
                                              set(signed), links or {}, {reserve})
        return counted[VA][ALICE], out, rows

    def at(self, days, n=0):
        return self.F + int(days * 86_400), (2, n)

    def test_a_deposit_that_stays_counts_in_full(self):
        self.assertEqual(self.keep([])[0], 10 * M)

    def test_leaving_after_funding_removes_what_left(self):
        t, o = self.at(1)
        self.assertEqual(self.keep([lib.Change(t, VA, "debit", owner=ALICE, amount=10 * M, order=o)])[0], 0)
        counted, out, _ = self.keep([lib.Change(t, VA, "debit", owner=ALICE, amount=4 * M, order=o)])
        self.assertEqual(counted, 6 * M)
        self.assertEqual(sum(c.amount for c in out if c.kind == "fund"), 6 * M)

    def test_a_move_to_another_signed_vault_within_7_days_counts(self):
        (t1, o1), (t2, o2) = self.at(1), self.at(2, 1)
        move = [lib.Change(t1, VA, "debit", owner=ALICE, amount=10 * M, order=o1),
                lib.Change(t2, VB, "credit", owner=ALICE, amount=10 * M, order=o2)]
        self.assertEqual(self.keep(move)[0], 10 * M)
        late = [move[0], lib.Change(self.at(9, 1)[0], VB, "credit", owner=ALICE, amount=10 * M, order=(3, 0))]
        self.assertEqual(self.keep(late)[0], 0)
        self.assertEqual(self.keep(move, signed=(VA,))[0], 0)

    def test_a_withdrawal_to_a_linked_address_counts_when_it_comes_back(self):
        (t1, o1), (t2, o2) = self.at(1), self.at(1.1, 1)
        move = [lib.Change(t1, VA, "debit", owner=ALICE, amount=10 * M, order=o1),
                lib.Change(t2, VB, "credit", owner=BOB, amount=10 * M, order=o2)]
        self.assertEqual(self.keep(move, links={BOB: ALICE})[0], 10 * M)
        self.assertEqual(self.keep(move)[0], 0)

    def test_never_more_than_planned_and_unfunded_counts_in_full(self):
        t, o = self.at(3)
        self.assertEqual(self.keep([lib.Change(t, VA, "credit", owner=ALICE, amount=5 * M, order=o)])[0], 10 * M)
        self.assertEqual(self.keep([], funded=False)[0], 10 * M)

    def test_a_window_ignores_later_withdrawals(self):
        t, o = self.at(40)
        leave = [lib.Change(t, VA, "debit", owner=ALICE, amount=10 * M, order=o)]
        self.assertEqual(self.keep(leave, window=30 * 86_400, scope="vault")[0], 10 * M)
        self.assertEqual(self.keep(leave)[0], 0)


if __name__ == "__main__":
    unittest.main()
