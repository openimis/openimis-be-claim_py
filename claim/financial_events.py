"""
Financial events published by the claim module.

Other modules (e.g. ledger) connect to these signals instead of binding to
claim service internals. Receivers run inside the transaction that stores the
change: if a receiver raises, the change is rolled back. A receiver that must
never block the claim (such as ledger posting) catches and records its own errors.
"""
from django.dispatch import Signal

# Sent once, when a claim is first stored with status VALUATED.
# Keyword arguments:
#   claim  - the Claim, already saved
#   amount - Decimal, the valuated amount (claim.valuated)
#   user   - the core User who processed the claim
claim_valuated = Signal()
