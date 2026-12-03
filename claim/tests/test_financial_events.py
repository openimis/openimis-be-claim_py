from decimal import Decimal
from unittest import mock

from django.test import TestCase

from claim.financial_events import claim_valuated
from claim.models import Claim, ClaimItem
from claim.services import processing_claim, set_claim_processed_or_valuated
from claim.test_helpers import (
    create_test_claim,
    create_test_claimitem,
    create_test_claimservice,
)
from claim.validations import validate_claim
from core.test_helpers import create_test_interactive_user
from insuree.test_helpers import create_test_insuree
from medical.test_helpers import create_test_item, create_test_service
from policy.test_helpers import create_test_policy2
from product.models import ProductItemOrService
from product.test_helpers import create_test_product


class ClaimValuatedEventTest(TestCase):
    """claim_valuated is sent once, when a claim is first stored as VALUATED."""

    def setUp(self) -> None:
        super().setUp()
        self.user = create_test_interactive_user()
        self.events = []

        def receiver(sender, **kwargs):
            self.events.append(kwargs)

        claim_valuated.connect(receiver, weak=False, dispatch_uid="test_claim_valuated")
        self.addCleanup(claim_valuated.disconnect, dispatch_uid="test_claim_valuated")

    def _create_claim(self, status=Claim.STATUS_CHECKED):
        insuree = create_test_insuree()
        product = create_test_product("FEVENT", custom_props={})
        create_test_policy2(product, insuree, link=True)
        service = create_test_service("V", custom_props={})
        item = create_test_item("D", custom_props={})
        claim = create_test_claim({"insuree_id": insuree.id})
        claim.health_facility.care_type = claim.health_facility.CARE_TYPE_BOTH
        claim.health_facility.save()
        create_test_claimservice(
            claim, custom_props={"service_id": service.id}, product=product
        )
        create_test_claimitem(
            claim, "D", custom_props={"item_id": item.id}, product=product
        )
        self.assertEqual(validate_claim(claim, True), [])
        claim.refresh_from_db()
        claim.status = status
        claim.save()
        return claim

    def test_checked_claim_valuated_sends_event_once(self):
        claim = self._create_claim()

        errors = processing_claim(claim, self.user, is_process=True)

        self.assertEqual(errors, [])
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.STATUS_VALUATED)
        self.assertEqual(len(self.events), 1)
        event = self.events[0]
        self.assertEqual(event["claim"].pk, claim.pk)
        self.assertEqual(event["user"], self.user)
        self.assertIsNotNone(claim.valuated)
        self.assertEqual(event["amount"], Decimal(str(claim.valuated)))

    def test_claim_valuated_while_validating_sends_event(self):
        # An entered claim is validated and valuated in one call: process_dedrem sets
        # VALUATED in memory before set_claim_processed_or_valuated stores it.
        claim = self._create_claim(status=Claim.STATUS_ENTERED)

        errors = processing_claim(claim, self.user, is_process=True)

        self.assertEqual(errors, [])
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.STATUS_VALUATED)
        self.assertIsNotNone(claim.valuated)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0]["amount"], Decimal(str(claim.valuated)))

    def test_claim_with_relative_prices_sends_no_event(self):
        claim = self._create_claim()
        ClaimItem.objects.filter(claim=claim).update(
            price_origin=ProductItemOrService.ORIGIN_RELATIVE
        )

        errors = processing_claim(claim, self.user, is_process=True)

        self.assertEqual(errors, [])
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.STATUS_PROCESSED)
        self.assertEqual(self.events, [])

    def test_rejected_claim_sends_no_event(self):
        claim = self._create_claim()

        set_claim_processed_or_valuated(claim, [{"code": 1}], self.user)

        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.STATUS_REJECTED)
        self.assertEqual(self.events, [])

    def test_saving_an_already_valuated_claim_sends_no_event(self):
        claim = self._create_claim()
        processing_claim(claim, self.user, is_process=True)
        self.events.clear()

        claim.refresh_from_db()
        set_claim_processed_or_valuated(claim, [], self.user)

        self.assertEqual(self.events, [])

    def test_failing_receiver_leaves_the_claim_unvaluated(self):
        claim = self._create_claim()
        failing = mock.Mock(side_effect=RuntimeError("ledger unavailable"))
        claim_valuated.connect(failing, weak=False, dispatch_uid="test_failing_receiver")
        self.addCleanup(claim_valuated.disconnect, dispatch_uid="test_failing_receiver")

        errors = processing_claim(claim, self.user, is_process=True)

        self.assertNotEqual(errors, [])
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.STATUS_CHECKED)
