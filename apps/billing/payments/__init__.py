"""
Payment providers: the interface (``base.py``), Razorpay (``razorpay.py``) and
which one handles what (``registry.py``). "Payments" in CLAUDE.md.

Nothing outside apps/billing imports from here, and nothing in here decides
what an account may do: that is ``apps.billing.entitlements``, from our own
``Subscription`` rows.
"""
