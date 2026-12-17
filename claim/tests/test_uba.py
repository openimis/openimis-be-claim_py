"""
User Business Access (UBA) for claims: the CLAIM_ADMIN credential on a health facility.

Two independent questions, kept apart because the implementation keeps them apart:

* the *rights* side - a right held in the UBA bag of a role (`RoleRight.uba`) is granted
  only on a health facility the user holds a CLAIM_ADMIN link on (`claim.uba.has_claim_perms`,
  i.e. `User.has_perms(perms, access_requirements=...)`), and only for the rights in that bag;
* the *rows* side - `Claim.get_queryset` narrows a user holding CLAIM_ADMIN links to the
  claims of the linked facilities, within the districts they are granted.

Ported from the Cameroon fork (mngoe/openimis-be-claim_py, feature/uba, test_uba.py) and
extended to the mutations, which on develop check the right on the claim's facility.
"""
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings

from claim.apps import DJANGO_PERMS, ClaimConfig
from claim.gql_mutations import (
    DeleteAttachmentMutation,
    DeleteClaimsMutation,
    SelectClaimsForReviewMutation,
)
from claim.models import Claim, ClaimAttachment, Feedback
from claim.services import ClaimCreateService
from claim.test_helpers import create_test_claim, create_test_claim_attachment
from claim.uba import (
    CLAIM_ADMIN_UBA_LINK_TYPE,
    HEALTH_FACILITY_MODEL,
    has_claim_perms,
    has_claim_perms_on_claim,
    has_claim_perms_somewhere,
)
from core import datetime, datetimedelta
from core.models import InteractiveUser
from core.test_helpers import (
    create_test_interactive_user,
    create_test_role_with_rights,
    create_test_user_business_access,
)
from core.uba_link_types import (
    get_uba_link_type,
    register_uba_link_type,
    unregister_uba_link_type,
)
from location.models import Location
from location.test_helpers import (
    assign_user_districts,
    create_basic_test_locations,
    create_test_health_facility,
)

QUERY = DJANGO_PERMS["claim"]["query"][1]
CREATE = DJANGO_PERMS["claim"]["create"][1]
UPDATE = DJANGO_PERMS["claim"]["update"][1]
DELETE = DJANGO_PERMS["claim"]["delete"][1]


def claim_rights():
    """
    Every right the claim module declares, read off `DJANGO_PERMS` so that a right added
    to the module is covered without touching this file: `(entity.action, right)` pairs.
    """
    return sorted(
        {
            (f"{entity}.{action}", str(right))
            for entity, actions in DJANGO_PERMS.items()
            for action, (_name, right) in actions.items()
        }
    )


class ClaimAdminLinkTypeMixin:
    """
    The CLAIM_ADMIN credential is registered on the health facility by core (with the
    backfill of the claim administrators). Registered here only while a core without that
    registration is installed, and removed again, so the tests run against both.
    """

    @classmethod
    def setUpClass(cls):
        cls._registered_link_type = get_uba_link_type(CLAIM_ADMIN_UBA_LINK_TYPE) is None
        if cls._registered_link_type:
            register_uba_link_type(
                CLAIM_ADMIN_UBA_LINK_TYPE, "Claim administrator", models=(HEALTH_FACILITY_MODEL,)
            )
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        if cls._registered_link_type:
            unregister_uba_link_type(CLAIM_ADMIN_UBA_LINK_TYPE)

    def setUp(self):
        super().setUp()
        cache.clear()

    def tearDown(self):
        cache.clear()
        super().tearDown()

    @staticmethod
    def link(user, health_facility, link_type=CLAIM_ADMIN_UBA_LINK_TYPE, **custom_props):
        return create_test_user_business_access(
            user=user, business_object=health_facility, link_type=link_type,
            custom_props=custom_props or None,
        )

    @staticmethod
    def user_with(username, uba_rights=(), rights=(), districts=()):
        role = create_test_role_with_rights(
            name=f"UBA claim {username}", rights=list(rights), uba_rights=list(uba_rights)
        )
        user = create_test_interactive_user(username=username, roles=[role.id])
        if districts:
            assign_user_districts(user, districts)
        return user


class ClaimAdminUbaRightsTest(ClaimAdminLinkTypeMixin, TestCase):
    """A CLAIM_ADMIN link grants the UBA rights on that facility, and only there."""

    @classmethod
    def setUpTestData(cls):
        create_basic_test_locations()
        district = Location.objects.get(code="R1D1", validity_to__isnull=True)
        cls.linked_hf = create_test_health_facility(code="UBAHF1", location_id=district.id)
        cls.other_hf = create_test_health_facility(code="UBAHF2", location_id=district.id)
        cls.rights = claim_rights()

        # one role carrying every claim right in its UBA bag, so the tests can walk the
        # rights without rebuilding a role per right
        cls.claim_admin_user = cls.user_with(
            "ubaclaimadmin", uba_rights=sorted({int(right) for _, right in cls.rights}))
        cls.claim_link = cls.link(cls.claim_admin_user, cls.linked_hf)

        # a second role carrying a single right: the link does not hand over the module
        cls.one_right = str(QUERY)
        cls.one_right_user = cls.user_with("ubaclaimone", uba_rights=[QUERY])
        cls.link(cls.one_right_user, cls.linked_hf)

    # --- a UBA right is never global ------------------------------------------- #

    def test_no_claim_right_is_granted_without_a_business_map(self):
        for name, right in self.rights:
            with self.subTest(right=right, config=name):
                self.assertFalse(
                    self.claim_admin_user.has_perms([right]),
                    f"{name} ({right}) leaked into the global bag",
                )

    # --- granted on the linked facility, and there only ------------------------ #

    def test_every_claim_right_is_granted_on_the_linked_health_facility(self):
        for name, right in self.rights:
            with self.subTest(right=right, config=name):
                self.assertTrue(
                    has_claim_perms(self.claim_admin_user, [right], self.linked_hf),
                    f"{name} ({right}) denied on the linked health facility",
                )

    def test_the_facility_may_be_named_by_its_primary_key(self):
        self.assertTrue(has_claim_perms(self.claim_admin_user, [self.one_right], self.linked_hf.id))
        self.assertFalse(has_claim_perms(self.claim_admin_user, [self.one_right], self.other_hf.id))

    def test_no_claim_right_is_granted_on_another_health_facility(self):
        for name, right in self.rights:
            with self.subTest(right=right, config=name):
                self.assertFalse(
                    has_claim_perms(self.claim_admin_user, [right], self.other_hf),
                    f"{name} ({right}) granted on a health facility with no link",
                )

    def test_only_the_rights_in_the_uba_bag_are_granted_on_the_linked_facility(self):
        self.assertTrue(has_claim_perms(self.one_right_user, [self.one_right], self.linked_hf))
        for name, right in self.rights:
            if right == self.one_right:
                continue
            with self.subTest(right=right, config=name):
                self.assertFalse(
                    has_claim_perms(self.one_right_user, [right], self.linked_hf),
                    f"{name} ({right}) granted although it is not in the role's UBA bag",
                )

    # --- the credential is part of the demand ---------------------------------- #

    def test_another_credential_on_the_same_facility_grants_nothing(self):
        user = self.user_with("ubaclaimwrongcred", uba_rights=[QUERY])
        self.link(user, self.linked_hf, link_type="ENROLMENT")
        self.assertFalse(has_claim_perms(user, [self.one_right], self.linked_hf))
        self.assertFalse(has_claim_perms_somewhere(user, [self.one_right]))

    def test_a_user_without_any_link_is_denied_everywhere(self):
        user = self.user_with("ubaclaimnolink", uba_rights=[QUERY, UPDATE])
        self.assertFalse(has_claim_perms(user, [self.one_right], self.linked_hf))
        self.assertFalse(has_claim_perms_somewhere(user, [self.one_right]))

    def test_a_global_right_is_granted_everywhere(self):
        user = self.user_with("ubaclaimglobal", rights=[QUERY])
        self.assertTrue(has_claim_perms(user, [self.one_right], self.other_hf))
        self.assertTrue(has_claim_perms(user, [self.one_right]))
        self.assertTrue(has_claim_perms_somewhere(user, [self.one_right]))

    # --- the link has to be live ----------------------------------------------- #

    def test_an_inactive_link_grants_nothing(self):
        self.claim_link.active = False
        self.claim_link.save()
        cache.clear()
        self.assertFalse(has_claim_perms(self.claim_admin_user, [self.one_right], self.linked_hf))

    def test_an_expired_link_grants_nothing(self):
        self.claim_link.date_valid_to = datetime.datetime.now() - datetimedelta(days=1)
        self.claim_link.save()
        cache.clear()
        self.assertFalse(has_claim_perms(self.claim_admin_user, [self.one_right], self.linked_hf))

    # --- a claim being moved needs the right on both facilities ----------------- #

    def test_updating_a_claim_needs_the_right_on_its_facility_and_the_new_one(self):
        claim = create_test_claim({"code": "UBAUPD1", "health_facility": self.linked_hf})
        perms = [str(UPDATE)]
        self.assertTrue(has_claim_perms_on_claim(
            self.claim_admin_user, perms, claim.uuid, self.linked_hf.id))
        # moving it to a facility the user is not linked to
        self.assertFalse(has_claim_perms_on_claim(
            self.claim_admin_user, perms, claim.uuid, self.other_hf.id))
        other_claim = create_test_claim({"code": "UBAUPD2", "health_facility": self.other_hf})
        # moving a foreign claim onto the linked facility
        self.assertFalse(has_claim_perms_on_claim(
            self.claim_admin_user, perms, other_claim.uuid, self.linked_hf.id))

    def test_creating_a_claim_needs_the_right_on_its_facility(self):
        service = ClaimCreateService(self.claim_admin_user)
        service._validate_permissions(self.linked_hf.id)
        with self.assertRaises(PermissionDenied):
            service._validate_permissions(self.other_hf.id)


@override_settings(ROW_SECURITY=True)
class ClaimAdminUbaRowSecurityTest(ClaimAdminLinkTypeMixin, TestCase):
    """
    `Claim.get_queryset` narrows a claim administrator to the facilities they are linked
    to. It is the entry point the REST/FHIR API uses too, so the rule is not GraphQL only.

    The narrowing is AND'ed with the district filter the user already had: every user here
    is assigned to the district holding both facilities; a credential restricts within
    what the user was granted, it never reaches outside it.
    """

    @classmethod
    def setUpTestData(cls):
        create_basic_test_locations()
        cls.district = Location.objects.get(code="R1D1", validity_to__isnull=True)
        cls.far_district = Location.objects.get(code="R2D1", validity_to__isnull=True)
        cls.linked_hf = create_test_health_facility(code="UBARW1", location_id=cls.district.id)
        cls.other_hf = create_test_health_facility(code="UBARW2", location_id=cls.district.id)
        cls.far_hf = create_test_health_facility(code="UBARW3", location_id=cls.far_district.id)

        rights = [QUERY, UPDATE, DELETE]
        cls.linked_user = cls.user_with("ubarowslinked", uba_rights=rights, districts=["R1D1"])
        cls.plain_user = cls.user_with("ubarowsplain", rights=rights, districts=["R1D1"])
        cls.link(cls.linked_user, cls.linked_hf)

        cls.linked_claim = create_test_claim({"code": "UBACLM1", "health_facility": cls.linked_hf})
        cls.other_claim = create_test_claim({"code": "UBACLM2", "health_facility": cls.other_hf})
        cls.far_claim = create_test_claim({"code": "UBACLM3", "health_facility": cls.far_hf})
        cls.linked_attachment = create_test_claim_attachment(cls.linked_claim, {"title": "UBA-ATT-1"})
        cls.other_attachment = create_test_claim_attachment(cls.other_claim, {"title": "UBA-ATT-2"})

    def _claims_for(self, user):
        return set(
            Claim.get_queryset(Claim.objects.filter(code__startswith="UBACLM"), user)
            .values_list("code", flat=True)
        )

    def _reload(self, claim):
        return Claim.objects.get(uuid=claim.uuid, validity_to__isnull=True)

    # --- rows -------------------------------------------------------------------- #

    def test_a_claim_admin_only_sees_the_claims_of_the_linked_facility(self):
        self.assertEqual({"UBACLM1"}, self._claims_for(self.linked_user))

    def test_a_user_without_a_link_keeps_the_district_scope(self):
        # no credential, so the plain district filter stands: a link narrows, its
        # absence does not
        self.assertEqual({"UBACLM1", "UBACLM2"}, self._claims_for(self.plain_user))

    def test_a_second_link_widens_to_both_facilities(self):
        self.link(self.linked_user, self.other_hf)
        self.assertEqual({"UBACLM1", "UBACLM2"}, self._claims_for(self.linked_user))

    def test_a_link_outside_the_assigned_districts_grants_nothing(self):
        user = self.user_with("ubarowsfar", uba_rights=[QUERY], districts=["R1D1"])
        self.link(user, self.far_hf)
        self.assertEqual(set(), self._claims_for(user))

    def test_the_links_replace_the_facility_pinned_on_a_claim_administrator(self):
        # health_facility_id is the single-valued form of the credential: with links, the
        # claim administrator sees the linked facilities, in whichever district they are
        user = self.user_with("ubarowspinned", uba_rights=[QUERY])
        InteractiveUser.objects.filter(id=user.i_user.id).update(health_facility_id=self.linked_hf.id)
        user.i_user.refresh_from_db()
        self.link(user, self.linked_hf)
        self.link(user, self.far_hf)
        self.assertEqual({"UBACLM1", "UBACLM3"}, self._claims_for(user))

    @override_settings(ROW_SECURITY=False)
    def test_the_links_narrow_even_without_row_security(self):
        # a right held in the UBA bag is only granted on the linked facilities, so the
        # rows stay narrowed when the deployment turns the location filter off
        self.assertEqual({"UBACLM1"}, self._claims_for(self.linked_user))

    def test_attachments_follow_the_claim(self):
        titles = set(
            ClaimAttachment.get_queryset(ClaimAttachment.objects.all(), self.linked_user)
            .filter(title__startswith="UBA-ATT-")
            .values_list("title", flat=True)
        )
        self.assertEqual({"UBA-ATT-1"}, titles)

    def test_feedback_is_narrowed_the_same_way(self):
        # a Feedback has no health facility of its own; it reaches one through its claim
        linked = Feedback.objects.create(
            claim=self.linked_claim, audit_user_id=-1, validity_from="2019-01-01")
        Feedback.objects.create(
            claim=self.other_claim, audit_user_id=-1, validity_from="2019-01-01")
        visible = Feedback.get_queryset(
            Feedback.objects.filter(claim__code__startswith="UBACLM"), self.linked_user)
        self.assertEqual([linked.id], [row.id for row in visible])

    # --- opening the search ------------------------------------------------------ #

    def test_the_claim_search_is_open_to_a_linked_claim_admin(self):
        # the search right only sits in the UBA bag: the list names no facility, so the
        # CLAIM_ADMIN link is what opens it, get_queryset then scoping the rows
        self.assertTrue(has_claim_perms_somewhere(self.linked_user, ClaimConfig.gql_query_claims_perms))

    def test_the_claim_search_is_closed_without_a_link(self):
        user = self.user_with("ubarowsnolink", uba_rights=[QUERY], districts=["R1D1"])
        self.assertFalse(has_claim_perms_somewhere(user, ClaimConfig.gql_query_claims_perms))

    # --- mutations --------------------------------------------------------------- #

    def test_a_bulk_mutation_only_changes_the_claims_of_the_linked_facility(self):
        user = self.user_with("ubarowsreview", uba_rights=[QUERY, UPDATE], districts=["R1D1"])
        self.link(user, self.linked_hf)
        other_status = self._reload(self.other_claim).review_status
        errors = SelectClaimsForReviewMutation.async_mutate(
            user, uuids=[self.linked_claim.uuid, self.other_claim.uuid])
        self.assertEqual(Claim.REVIEW_SELECTED, self._reload(self.linked_claim).review_status)
        self.assertEqual(other_status, self._reload(self.other_claim).review_status)
        # the foreign claim is reported as not found
        self.assertTrue(errors)

    def test_a_right_missing_from_the_uba_bag_refuses_the_mutation(self):
        # the link is there, but the role carries no delete right in either bag
        user = self.user_with("ubarowsnodelete", uba_rights=[QUERY], districts=["R1D1"])
        self.link(user, self.linked_hf)
        with self.assertRaises(PermissionDenied):
            DeleteClaimsMutation.async_mutate(user, uuids=[self.linked_claim.uuid])
        self.assertIsNone(self._reload(self.linked_claim).validity_to)

    def test_a_mutation_on_a_foreign_attachment_is_refused(self):
        errors = DeleteAttachmentMutation.async_mutate(self.linked_user, id=str(self.other_attachment.id))
        self.assertTrue(errors)
        self.assertTrue(
            ClaimAttachment.objects.filter(id=self.other_attachment.id, validity_to__isnull=True).exists()
        )

    def test_a_mutation_on_a_linked_attachment_is_accepted(self):
        errors = DeleteAttachmentMutation.async_mutate(self.linked_user, id=str(self.linked_attachment.id))
        self.assertFalse(errors)
        self.assertFalse(
            ClaimAttachment.objects.filter(id=self.linked_attachment.id, validity_to__isnull=True).exists()
        )
