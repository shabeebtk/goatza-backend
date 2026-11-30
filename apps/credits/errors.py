"""
The refusals of the wallet. Each is a ``BillingError`` (a stable ``code``, a
sentence, an HTTP status), so billing's views map them with no extra code.

The codes are a contract with the frontend. Add one; never rename one.
"""

from apps.billing.errors import BillingError

NOT_ENOUGH_MESSAGE = "You don't have enough credits for this."


class InsufficientCredits(BillingError):
    """
    A spend asked for more than the account has (4B). Nothing was taken: a
    spend is all or nothing.
    """

    def __init__(self, *, balance, needed, message=NOT_ENOUGH_MESSAGE):
        super().__init__("not_enough_credits", message, 400)
        self.balance = balance
        self.needed = needed

    def __repr__(self):
        return (
            f"InsufficientCredits(balance={self.balance}, "
            f"needed={self.needed})"
        )
