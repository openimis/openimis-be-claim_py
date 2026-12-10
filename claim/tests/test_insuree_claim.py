from datetime import date
from unittest.mock import Mock

from django.test import RequestFactory, TestCase, override_settings
from graphene import Schema
from graphene.test import Client

from claim.models import Claim
from claim.schema import Query
from claim.services import claim_update
from claim.test_helpers import create_test_claim, create_test_claimservice
from claim.validations import validate_assign_prod_elt
from product.test_helpers import create_test_product_service


@override_settings(ROW_SECURITY=False)
class InsureeClaimTest(TestCase):
    def setUp(self):
        self.claim = create_test_claim(custom_props={
            "visit_type": Claim.INSUREE_CLAIM,
            "patient_condition": None,
            "referral_code": None,
        })

    def test_visit_type_is_persisted_without_referral_information(self):
        self.claim.refresh_from_db()

        self.assertEqual(self.claim.visit_type, "I")
        self.assertIsNone(self.claim.refer_from_id)
        self.assertIsNone(self.claim.refer_to_id)
        self.assertIsNone(self.claim.referral_code)
        self.assertIsNone(self.claim.patient_condition)

    def test_update_preserves_insuree_visit_type(self):
        claim_update(self.claim, {"explanation": "Insuree reimbursement"}, Mock())
        self.claim.refresh_from_db()

        self.assertEqual(self.claim.visit_type, Claim.INSUREE_CLAIM)
        self.assertEqual(self.claim.explanation, "Insuree reimbursement")

    def test_graphql_filters_insuree_claims_separately(self):
        for visit_type in ("O", "E", "R"):
            create_test_claim(custom_props={"visit_type": visit_type})

        client = Client(Schema(query=Query))
        request = RequestFactory().get("/graphql")
        request.user = Mock(has_perms=Mock(return_value=True))
        result = client.execute(
            '''query {
                claims(visitType: "I") {
                    edges { node { uuid visitType } }
                }
            }''',
            context_value=request,
        )

        self.assertNotIn("errors", result)
        self.assertEqual(result["data"]["claims"]["edges"], [{"node": {
            "uuid": str(self.claim.uuid), "visitType": "I",
        }}])

    def test_insuree_claim_uses_ordinary_limits_for_adults_and_children(self):
        claim_service = create_test_claimservice(self.claim)
        product_service = create_test_product_service(
            self.claim.insuree.insuree_policies.first().policy.product,
            claim_service.service,
            custom_props={
                "limitation_type": "F",
                "limit_adult": 100,
                "limit_child": 50,
                "limitation_type_e": "F",
                "limit_adult_e": 300,
                "limit_child_e": 150,
                "limitation_type_r": "F",
                "limit_adult_r": 200,
                "limit_child_r": 125,
            },
        )
        policy = self.claim.insuree.insuree_policies.first().policy
        for dob, expected_limit in ((date(1980, 1, 1), 100), (date(2015, 1, 1), 50)):
            with self.subTest(dob=dob):
                self.claim.insuree.dob = dob
                errors = validate_assign_prod_elt(
                    self.claim, claim_service, claim_service.service,
                    [product_service], date(2020, 1, 1), policies=[policy],
                )
                claim_service.refresh_from_db()

                self.assertEqual(errors, [])
                self.assertEqual(claim_service.limitation_value, expected_limit)
                self.assertEqual(self.claim.visit_type, Claim.INSUREE_CLAIM)
