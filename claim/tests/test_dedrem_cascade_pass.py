"""The cascade pass (DedRemPass): rows read once, unchanged rows kept, and the
later claims skipped once the change is absorbed. Same scenario as test_dedrem:
ceiling 1000, one item priced 100, one policy."""

from unittest import mock

from django.test import TestCase, override_settings

from claim.models import Claim, ClaimDedRem
from claim.tests.test_dedrem import DedRemScenarioMixin


@override_settings(ROW_SECURITY=False)
class DedRemCascadePassTest(DedRemScenarioMixin, TestCase):

    def _count_dedrem_computations(self):
        from claim import services, validations

        counter = mock.Mock(side_effect=validations.process_dedrem)
        for module in (services, validations):
            patcher = mock.patch.object(module, "process_dedrem", counter)
            patcher.start()
            self.addCleanup(patcher.stop)
        return counter

    @staticmethod
    def computed(counter):
        return [call.args[0].id for call in counter.call_args_list]

    def test_absorbed_change_recalculates_nothing(self):
        # B takes 700, C the 300 left, D nothing: the ceiling is reached.
        claim_b = self.submit(self.make_claim(8))
        claim_c = self.submit(self.make_claim(6))
        claim_d = self.submit(self.make_claim(4))
        rows = {claim.id: self.row(claim).id for claim in (claim_b, claim_c, claim_d)}
        counter = self._count_dedrem_computations()

        # A is earlier but comes last: it counts the 1000 already taken and gets
        # nothing, so the consumption the later claims count does not change.
        claim_a = self.submit(self.make_claim(10))

        self.assertEqual(self.row(claim_a).rem_g, 0)
        self.assertEqual(self.computed(counter), [claim_a.id])
        for claim in (claim_b, claim_c, claim_d):
            self.assertEqual(self.row(claim).id, rows[claim.id])
        self.assertEqual(
            [self.row(c).rem_g for c in (claim_b, claim_c, claim_d)], [700, 300, 0]
        )

    def test_released_amount_flows_until_absorbed(self):
        claim_b = self.submit(self.make_claim(8))
        claim_c = self.submit(self.make_claim(6))
        claim_d = self.submit(self.make_claim(4))
        claim_e = self.submit(self.make_claim(2))
        row_e = self.row(claim_e).id
        counter = self._count_dedrem_computations()

        # B releases 700: C takes them back (700), D the 300 left, and nothing
        # changes for E any more, which is not recalculated.
        self.reject_at_review(claim_b)

        self.assertFalse(
            ClaimDedRem.objects.filter(claim=claim_b, *ClaimDedRem.filter_validity()).exists()
        )
        self.assertEqual(self.row(claim_c).rem_g, 700)
        self.assertEqual(self.row(claim_d).rem_g, 300)
        self.assertEqual(self.row(claim_e).rem_g, 0)
        self.assertNotIn(claim_e.id, self.computed(counter))
        self.assertEqual(self.row(claim_e).id, row_e)

    def test_unchanged_recalculation_keeps_its_row(self):
        # below the ceiling, a later claim is recalculated but keeps its row
        claim_b = self.submit(self.make_claim(8, qty=2))
        claim_c = self.submit(self.make_claim(6, qty=2))
        rows = {claim.id: self.row(claim).id for claim in (claim_b, claim_c)}
        counter = self._count_dedrem_computations()

        claim_a = self.submit(self.make_claim(10, qty=2))

        self.assertEqual(self.row(claim_a).rem_g, 200)
        self.assertEqual(sorted(self.computed(counter)), sorted([claim_a.id, claim_b.id, claim_c.id]))
        for claim in (claim_b, claim_c):
            self.assertEqual(self.row(claim).rem_g, 200)
            self.assertEqual(self.row(claim).id, rows[claim.id])

    def test_claim_recalculated_by_the_cascade_is_valuated_with_its_amount(self):
        # C first gets the 300 left under the ceiling, then 700 once B is rejected.
        claim_b = self.submit(self.make_claim(8))
        claim_c = self.submit(self.make_claim(6))
        self.assertEqual(self.row(claim_c).rem_g, 300)
        self.reject_at_review(claim_b)
        self.assertEqual(self.row(claim_c).rem_g, 700)

        self.process(claim_c)
        self.assertEqual(claim_c.status, Claim.STATUS_VALUATED)
        self.assertEqual(claim_c.approved, 700)
        self.assertEqual(claim_c.valuated, claim_c.approved)
        self.assertEqual(claim_c.remunerated, claim_c.approved)
