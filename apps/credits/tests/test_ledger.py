"""credit_service: the only writer of lots and the ledger."""

import random
import threading
from datetime import timedelta

from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from apps.billing.entitlements import account_for_user
from apps.credits.errors import InsufficientCredits
from apps.credits.models import CreditLot, CreditTransaction
from apps.credits.services import credit_service
from apps.credits.tests.base import CreditsTestBase
from apps.orgpages.tests.base import make_user


class AddLotTests(CreditsTestBase):

    def test_a_lot_and_one_credit_row_for_the_whole_amount(self):
        lot = self.give(credits=300, source="grant", note="Thanks")
        txn = CreditTransaction.objects.get()
        self.assertEqual(lot.credits_total, 300)
        self.assertEqual(lot.credits_remaining, 300)
        self.assertEqual(lot.user, self.p1)
        self.assertEqual(lot.note, "Thanks")
        self.assertEqual((txn.kind, txn.amount, txn.balance_after), ("credit", 300, 300))
        self.assertEqual(txn.allocations, [{"lot_id": str(lot.pk), "amount": 300}])
        self.assertEqual(credit_service.balance(self.me), 300)

    def test_refuses_nonsense(self):
        now = timezone.now()
        for credits in (0, -5, 1.5, True):
            with self.assertRaises(ValueError):
                credit_service.add_lot(
                    self.me, source="grant", credits=credits,
                    expires_at=now + timedelta(days=1), reason="x",
                )
        with self.assertRaises(ValueError):
            credit_service.add_lot(
                self.me, source="grant", credits=5, expires_at=now, reason="x",
                now=now,
            )
        with self.assertRaises(ValueError):
            credit_service.add_lot(
                self.me, source="gift", credits=5,
                expires_at=now + timedelta(days=1), reason="x",
            )
        self.assertFalse(CreditLot.objects.exists())

    def test_once_per_payment(self):
        from apps.billing.models import Payment

        payment = Payment.objects.create(
            user=self.p1, provider="razorpay", account="primary",
            provider_payment_id="pay_once", amount=100, currency="INR",
            status="captured",
        )
        first = self.give(credits=100, payment=payment)
        again, txn = credit_service.add_lot(
            self.me, source="pack", credits=100,
            expires_at=timezone.now() + timedelta(days=5), reason="x",
            payment=payment,
        )
        self.assertEqual(again, first)
        self.assertIsNone(txn)
        self.assertEqual(CreditLot.objects.count(), 1)
        self.assertEqual(CreditTransaction.objects.count(), 1)

    def test_an_org_has_its_own_wallet(self):
        self.give(self.club_account, credits=200)
        self.give(credits=50)
        self.assertEqual(credit_service.balance(self.club_account), 200)
        self.assertEqual(credit_service.balance(self.me), 50)


class SpendTests(CreditsTestBase):

    def test_soonest_expiry_first_across_lots(self):
        now = timezone.now()
        late = self.give(credits=100, days=300, now=now)
        soon = self.give(credits=30, days=5, now=now)
        middle = self.give(credits=40, days=50, now=now)

        txn = credit_service.spend(
            self.me, 50, reason="Boost", ref_type="boost", ref_id="b1", now=now
        )

        self.assertEqual((txn.kind, txn.amount, txn.balance_after), ("debit", -50, 120))
        self.assertEqual(txn.allocations, [
            {"lot_id": str(soon.pk), "amount": 30},
            {"lot_id": str(middle.pk), "amount": 20},
        ])
        for lot, left in ((soon, 0), (middle, 20), (late, 100)):
            lot.refresh_from_db()
            self.assertEqual(lot.credits_remaining, left)
        self.assertEqual((txn.ref_type, txn.ref_id), ("boost", "b1"))

    def test_ties_go_by_arrival(self):
        now = timezone.now()
        first = self.give(credits=10, days=5, now=now)
        second = self.give(credits=10, days=5, now=now + timedelta(seconds=1))
        txn = credit_service.spend(
            self.me, 10, reason="x", ref_type="", ref_id="",
            now=now + timedelta(seconds=2),
        )
        self.assertEqual(txn.allocations, [{"lot_id": str(first.pk), "amount": 10}])
        second.refresh_from_db()
        self.assertEqual(second.credits_remaining, 10)

    def test_too_few_takes_nothing(self):
        self.give(credits=30)
        self.give(credits=20)
        with self.assertRaises(InsufficientCredits) as caught:
            credit_service.spend(self.me, 51, reason="x", ref_type="", ref_id="")
        self.assertEqual(caught.exception.code, "not_enough_credits")
        self.assertEqual(caught.exception.balance, 50)
        self.assertEqual(caught.exception.needed, 51)
        self.assertEqual(credit_service.balance(self.me), 50)
        self.assertFalse(CreditTransaction.objects.filter(kind="debit").exists())

    def test_expired_credits_are_swept_not_spent(self):
        now = timezone.now()
        old = self.give(credits=100, days=1, now=now)
        fresh = self.give(credits=10, days=30, now=now)
        later = now + timedelta(days=2)

        with self.assertRaises(InsufficientCredits):
            credit_service.spend(self.me, 50, reason="x", ref_type="", ref_id="", now=later)

        txn = credit_service.spend(self.me, 10, reason="x", ref_type="", ref_id="", now=later)
        self.assertEqual(txn.allocations, [{"lot_id": str(fresh.pk), "amount": 10}])
        expire = CreditTransaction.objects.get(kind="expire")
        self.assertEqual(expire.amount, -100)
        self.assertEqual(expire.allocations, [{"lot_id": str(old.pk), "amount": 100}])
        self.assertEqual(txn.balance_after, 0)
        self.assert_invariant(self.me, later)


class RefundTests(CreditsTestBase):

    def spend(self, amount, now=None):
        return credit_service.spend(
            self.me, amount, reason="Boost", ref_type="boost", ref_id="b9", now=now
        )

    def test_a_whole_spend_goes_back_to_the_same_lots(self):
        now = timezone.now()
        soon = self.give(credits=30, days=5, now=now)
        late = self.give(credits=100, days=300, now=now)
        debit = self.spend(50, now=now)

        refund = credit_service.refund(debit, reason="Boost cancelled", now=now)

        self.assertEqual((refund.kind, refund.amount, refund.balance_after), ("refund", 50, 130))
        self.assertEqual(refund.refund_of, debit)
        self.assertEqual((refund.ref_type, refund.ref_id), ("boost", "b9"))
        # Latest expiry first: the late lot gets its 20 back, then the soon one.
        self.assertEqual(refund.allocations, [
            {"lot_id": str(late.pk), "amount": 20},
            {"lot_id": str(soon.pk), "amount": 30},
        ])
        soon.refresh_from_db()
        late.refresh_from_db()
        self.assertEqual((soon.credits_remaining, late.credits_remaining), (30, 100))

    def test_partly_and_never_beyond_the_spend(self):
        self.give(credits=100)
        debit = self.spend(60)
        first = credit_service.refund(debit, 25, reason="Part")
        second = credit_service.refund(debit, 100, reason="Rest")
        third = credit_service.refund(debit, reason="Again")
        self.assertEqual(first.amount, 25)
        self.assertEqual(second.amount, 35)
        self.assertIsNone(third)
        self.assertEqual(credit_service.balance(self.me), 100)

    def test_an_expired_lot_takes_nothing_back(self):
        now = timezone.now()
        soon = self.give(credits=30, days=2, now=now)
        self.give(credits=100, days=300, now=now)
        debit = self.spend(50, now=now)  # 30 from soon, 20 from late
        later = now + timedelta(days=3)

        refund = credit_service.refund(debit, reason="x", now=later)

        self.assertEqual(refund.amount, 20)  # soon's 30 is lost
        soon.refresh_from_db()
        self.assertEqual(soon.credits_remaining, 0)
        self.assertIsNone(credit_service.refund(debit, reason="x", now=later))
        self.assert_invariant(self.me, later)

    def test_never_into_a_reversed_lot(self):
        lot = self.give(credits=100)
        debit = self.spend(40)
        credit_service.reverse_lot(lot, reason="Refunded", by=None)
        self.assertIsNone(credit_service.refund(debit, reason="x"))
        lot.refresh_from_db()
        self.assertEqual(lot.credits_remaining, 0)

    def test_only_a_spend_is_refunded(self):
        self.give(credits=10)
        credit = CreditTransaction.objects.get()
        with self.assertRaises(ValueError):
            credit_service.refund(credit, reason="x")


class ExpireAndReverseTests(CreditsTestBase):

    def test_expire_due_once_per_account_per_run(self):
        now = timezone.now()
        a = self.give(credits=10, days=1, now=now)
        b = self.give(credits=20, days=2, now=now)
        self.give(credits=30, days=30, now=now)
        club = self.give(self.club_account, credits=5, days=1, now=now)
        later = now + timedelta(days=3)

        counts = credit_service.expire_due(later)

        self.assertEqual(counts, {"accounts": 2, "lots": 3, "credits": 35, "failed": 0})
        mine = CreditTransaction.objects.get(user=self.p1, kind="expire")
        self.assertEqual(mine.amount, -30)
        self.assertEqual(mine.balance_after, 30)
        self.assertEqual(
            {part["lot_id"] for part in mine.allocations}, {str(a.pk), str(b.pk)}
        )
        club.refresh_from_db()
        self.assertEqual(club.credits_remaining, 0)
        self.assertEqual(
            credit_service.expire_due(later),
            {"accounts": 0, "lots": 0, "credits": 0, "failed": 0},
        )

    def test_reverse_takes_only_what_is_left(self):
        lot = self.give(credits=550)
        credit_service.spend(self.me, 100, reason="x", ref_type="", ref_id="")
        txn = credit_service.reverse_lot(lot, reason="Refunded · duplicate charge", by=self.owner)
        self.assertEqual((txn.kind, txn.amount, txn.balance_after), ("reversal", -450, 0))
        self.assertEqual(txn.created_by, self.owner)
        lot.refresh_from_db()
        self.assertEqual(lot.credits_remaining, 0)
        self.assertIsNotNone(lot.reversed_at)
        self.assertIsNone(credit_service.reverse_lot(lot, reason="again", by=None))
        self.assert_invariant(self.me)


class LedgerIsAppendOnlyTests(CreditsTestBase):

    def test_never_updated_or_deleted(self):
        self.give(credits=10)
        txn = CreditTransaction.objects.get()
        txn.reason = "edited"
        with self.assertRaises(TypeError):
            txn.save()
        with self.assertRaises(TypeError):
            txn.delete()
        with self.assertRaises(TypeError):
            CreditTransaction.objects.update(reason="edited")
        with self.assertRaises(TypeError):
            CreditTransaction.objects.all().delete()
        self.assertEqual(CreditTransaction.objects.get().reason, "Test credits")


class InvariantTests(CreditsTestBase):

    def test_the_invariant_holds_over_a_long_random_sequence(self):
        rng = random.Random(20261128)
        accounts = [self.me, self.club_account]
        now = timezone.now()
        debits = []

        for step in range(250):
            now += timedelta(hours=rng.randint(0, 72))
            account = rng.choice(accounts)
            op = rng.random()
            if op < 0.35:
                self.give(
                    account, credits=rng.randint(1, 400),
                    days=rng.randint(1, 120), now=now,
                    source=rng.choice(["pack", "autopay", "pro_monthly", "grant"]),
                )
            elif op < 0.7:
                try:
                    debits.append(credit_service.spend(
                        account, rng.randint(1, 250), reason="Boost",
                        ref_type="boost", ref_id=str(step), now=now,
                    ))
                except InsufficientCredits:
                    pass
            elif op < 0.85 and debits:
                debit = rng.choice(debits)
                amount = rng.choice([None, rng.randint(1, 100)])
                credit_service.refund(debit, amount, reason="Back", now=now)
            elif op < 0.92:
                lots = list(CreditLot.objects.filter(
                    **credit_service.account_fields(account)
                ))
                if lots:
                    credit_service.reverse_lot(rng.choice(lots), reason="Dup", by=None, now=now)
            else:
                credit_service.expire_due(now)

            for each in accounts:
                self.assert_invariant(each, now)

        for debit in debits:
            refunded = sum(
                row.amount for row in CreditTransaction.objects.filter(refund_of=debit)
            )
            self.assertLessEqual(refunded, -debit.amount)
        self.assertGreater(CreditTransaction.objects.filter(kind="debit").count(), 10)
        self.assertGreater(CreditTransaction.objects.filter(kind="refund").count(), 3)


class RaceTests(TransactionTestCase):
    """Two spends at once on one account: the account lock queues them."""

    def test_no_double_spend(self):
        user = make_user("racer", "Race Player")
        account = account_for_user(user)
        credit_service.add_lot(
            account, source="grant", credits=100,
            expires_at=timezone.now() + timedelta(days=5), reason="x",
        )
        barrier = threading.Barrier(2)
        outcomes = []

        def spend():
            try:
                barrier.wait()
                credit_service.spend(account, 70, reason="Boost", ref_type="", ref_id="")
                outcomes.append("spent")
            except InsufficientCredits:
                outcomes.append("refused")
            finally:
                connection.close()

        threads = [threading.Thread(target=spend) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(sorted(outcomes), ["refused", "spent"])
        self.assertEqual(credit_service.balance(account), 30)
        self.assertEqual(credit_service.ledger_total(account), 30)
