from decimal import Decimal

from django.test import override_settings

from claim.gql_mutations import SaveClaimReviewMutation
from claim.models import Claim, ClaimService, ClaimServiceItem, ClaimServiceService
from claim.test_helpers import create_test_claim, create_test_claimservice
from core.models.openimis_graphql_test_case import openIMISGraphQLTestCase
from core.test_helpers import create_right_only_user
from medical.test_helpers import create_test_item, create_test_service


@override_settings(ROW_SECURITY=False)
class SaveClaimReviewSubDetailTests(openIMISGraphQLTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = create_right_only_user(
            "reviewsubdetail", ["gql_mutation_deliver_claim_review_perms"]
        )

    def _package_claim(self, code, manual_price):
        parent = create_test_service(
            "S",
            custom_props={"code": f"{code}P", "manualPrice": manual_price, "price": 50},
        )
        sub_service = create_test_service("S", custom_props={"code": f"{code}S"})
        sub_item = create_test_item("D", custom_props={"code": f"{code}I"})
        claim = create_test_claim(custom_props={"code": code})
        claim_service = create_test_claimservice(claim, custom_props={"service": parent})
        ClaimServiceService.objects.create(
            service=sub_service,
            claim_service=claim_service,
            qty_provided=1,
            qty_displayed=1,
            price_asked=5,
        )
        ClaimServiceItem.objects.create(
            item=sub_item,
            claim_service=claim_service,
            qty_provided=1,
            qty_displayed=1,
            price_asked=2,
        )
        return claim, claim_service, sub_service, sub_item

    def _review(self, claim, claim_service, sub_service, sub_item):
        return SaveClaimReviewMutation.async_mutate(
            self.user,
            claim_uuid=claim.uuid,
            items=[],
            services=[
                {
                    "id": claim_service.id,
                    "service_id": claim_service.service_id,
                    "status": ClaimService.STATUS_PASSED,
                    "service_service_set": [
                        {
                            "sub_service_code": sub_service.code,
                            "qty_asked": Decimal(3),
                            "price_asked": Decimal(5),
                        }
                    ],
                    "service_item_set": [
                        {
                            "sub_item_code": sub_item.code,
                            "qty_asked": Decimal(4),
                            "price_asked": Decimal(2),
                        }
                    ],
                }
            ],
        )

    def _current(self, claim):
        return Claim.objects.get(uuid=claim.uuid, validity_to__isnull=True)

    def test_review_updates_sub_services_and_sub_items(self):
        claim, claim_service, sub_service, sub_item = self._package_claim("RVSUB", False)

        errors = self._review(claim, claim_service, sub_service, sub_item)

        self.assertIsNone(errors)
        self.assertEqual(
            ClaimServiceService.objects.get(claim_service=claim_service).qty_displayed, 3
        )
        self.assertEqual(
            ClaimServiceItem.objects.get(claim_service=claim_service).qty_displayed, 4
        )
        current = self._current(claim)
        self.assertEqual(current.claimed, Decimal(23))
        self.assertNotEqual(current.status, Claim.STATUS_REJECTED)

    def test_review_uses_the_manual_price_of_the_package_service(self):
        claim, claim_service, sub_service, sub_item = self._package_claim("RVMAN", True)

        errors = self._review(claim, claim_service, sub_service, sub_item)

        self.assertIsNone(errors)
        self.assertEqual(self._current(claim).claimed, Decimal(100))
