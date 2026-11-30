"""
Fixtures for the credits tests. NOTHING HERE TOUCHES THE NETWORK: the fake
provider of the payment tests (``FakeProvider``) stands behind every lookup,
with the real Razorpay HMACs.

``CreditsTestBase`` = PaymentsTestBase (an academy with owner / coach /
staff, three adult players, plans live, checkout open) + the credits seed
(packs and the two credits plans) + ``credits_open`` on.
"""

import json
from datetime import timedelta

from django.utils import timezone

from apps.billing.entitlements import account_for_org, account_for_user
from apps.billing.models import Plan, PlanPrice
from apps.billing.tests.payments_base import PaymentsTestBase, order_signature
from apps.credits.catalog import seed_credits
from apps.credits.models import CreditLot, CreditPack, CreditPurchase
from apps.credits.services import credit_service


def ts(value):
    return int(value.timestamp())


class CreditsTestBase(PaymentsTestBase):

    def setUp(self):
        super().setUp()
        # Migrations seed these; a TransactionTestCase earlier in a run may
        # have flushed them.
        seed_credits(CreditPack, Plan, PlanPrice)
        self.switch(credits_open=True)
        self.me = account_for_user(self.p1)
        self.club_account = account_for_org(self.org)

    # ---- the wallet ----

    def give(self, account=None, credits=100, days=30, source="grant",
             now=None, **fields):
        now = now or timezone.now()
        lot, _ = credit_service.add_lot(
            account or self.me,
            source=source,
            credits=credits,
            expires_at=now + timedelta(days=days),
            reason=fields.pop("reason", "Test credits"),
            now=now,
            **fields,
        )
        return lot

    def assert_invariant(self, account, now=None):
        now = now or timezone.now()
        credit_service.expire_due(now)
        lots = CreditLot.objects.filter(**credit_service.account_fields(account))
        remaining = sum(lot.credits_remaining for lot in lots)
        self.assertEqual(credit_service.ledger_total(account), remaining)
        self.assertEqual(credit_service.balance(account, now), remaining)
        return remaining

    # ---- packs ----

    def pack_checkout(self, pack_key="credits_550", user=None, org=None):
        body = {"pack_key": pack_key}
        if org is not None:
            return self.club(user or self.owner, "post", "credits/checkout",
                             body, org=org)
        return self.person(user or self.p1, "post", "credits/checkout", body)

    def purchase(self, response):
        self.assertEqual(response.status_code, 201, response.data)
        return CreditPurchase.objects.get(pk=response.data["data"]["purchase_id"])

    def pack_confirm_body(self, purchase, payment_id="pay_pack0001",
                     order_id=None):
        signed = order_id or purchase.provider_order_id
        return {
            "purchase_id": str(purchase.pk),
            "payment_id": payment_id,
            "signature": order_signature(signed, payment_id),
        }

    def confirm_pack(self, purchase, payment_id="pay_pack0001", user=None,
                     org=None, order_id=None):
        body = self.pack_confirm_body(purchase, payment_id, order_id)
        if org is not None:
            return self.club(user or self.owner, "post",
                             "credits/checkout/confirm", body, org=org)
        return self.person(user or self.p1, "post",
                           "credits/checkout/confirm", body)

    # ---- webhooks about orders ----

    def payment_entity(self, pay_id, order_id, amount=49900, status="captured",
                       **fields):
        return {"id": pay_id, "entity": "payment", "amount": amount,
                "currency": "INR", "status": status, "method": "upi",
                "vpa": "rahul@okhdfcbank", "order_id": order_id,
                "created_at": ts(timezone.now()), **fields}

    def order_event(self, event, order_id, payment=None, amount=49900,
                    status="paid"):
        payload = {"order": {"entity": {
            "id": order_id, "entity": "order", "amount": amount,
            "currency": "INR", "status": status, "receipt": "x",
            "created_at": ts(timezone.now()),
        }}}
        if payment is not None:
            payload["payment"] = {"entity": payment}
        return {"entity": "event", "event": event, "payload": payload,
                "created_at": ts(timezone.now())}

    def payment_event(self, event, payment):
        return {"entity": "event", "event": event,
                "payload": {"payment": {"entity": payment}},
                "created_at": ts(timezone.now())}


def as_json(response):
    return json.loads(json.dumps(response.data, default=str))
