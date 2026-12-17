import importlib
import xml.etree.ElementTree as ET
import logging
from decimal import Decimal
from typing import Callable, Dict

from medical.models import Item, Service

import core
from core.models import Officer
from django.db import transaction
from gettext import gettext as _

from core.signals import register_service_signal
from .apps import ClaimConfig
from .uba import (
    claim_admin_filter,
    has_claim_perms,
    restrict_to_claim_perms,
)
from .financial_events import claim_valuated
from django.conf import settings

from claim.models import (
    Claim,
    ClaimItem,
    ClaimService,
    ClaimDetail,
    ClaimDedRem,
    FeedbackPrompt,
)
from product.models import ProductItemOrService
from claim.utils import (
    process_items_relations,
    process_services_relations,
    get_valid_policies_qs,
    get_claim_target_date,
    approved_amount,
    order_by_target_date,
)
from .validations import (
    validate_claim,
    get_claim_category,
    process_dedrem,
    delete_claim_dedrems,
    DedRemBatch,
    REJECTION_REASON_INVALID_CLAIM,
)
from django.db.models import Subquery, F, OuterRef, Sum, FloatField
from django.db.models.functions import Coalesce
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError, ObjectDoesNotExist
from uuid import UUID
import datetime
logger = logging.getLogger(__name__)


@core.comparable
class ClaimElementSubmit(object):
    def __init__(self, type, code, quantity, price=None):
        self.type = type
        self.code = code
        self.price = price
        self.quantity = quantity

    def add_to_xmlelt(self, xmlelt):
        item = ET.SubElement(xmlelt, self.type)
        ET.SubElement(item, "%sCode" % self.type).text = "%s" % self.code
        if self.price:
            ET.SubElement(item, "%sPrice" % self.type).text = "%s" % self.price
        ET.SubElement(item, "%sQuantity" % self.type).text = "%s" % self.quantity

    def to_claim_provision(self):
        raise NotImplementedError()


@core.comparable
class ClaimItemSubmit(ClaimElementSubmit):
    def __init__(self, code, quantity, price=None):
        super().__init__(type="Item", code=code, price=price, quantity=quantity)

    def to_claim_provision(self):
        item = Item.objects.filter(validity_to__isnull=True, code=self.code).get()
        return ClaimItem(qty_provided=self.quantity, price_asked=self.price, item=item)


@core.comparable
class ClaimServiceSubmit(ClaimElementSubmit):
    def __init__(self, code, quantity, price=None):
        super().__init__(type="Service", code=code, price=price, quantity=quantity)

    def to_claim_provision(self):
        service = Service.objects.filter(validity_to__isnull=True, code=self.code).get()
        return ClaimService(
            qty_provided=self.quantity, price_asked=self.price, service=service
        )


# FIXME only used in test,should be moved to test_helpers
@core.comparable
class ClaimSubmit(object):
    def __init__(
        self,
        date,
        code,
        icd_code,
        total,
        start_date,
        insuree_chf_id,
        health_facility_code,
        claim_admin_code,
        item_submits=None,
        service_submits=None,
        end_date=None,
        icd_code_1=None,
        icd_code_2=None,
        icd_code_3=None,
        icd_code_4=None,
        visit_type=None,
        guarantee_no=None,
        comment=None,
    ):
        self.date = date
        self.code = code
        self.icd_code = icd_code
        self.total = total
        self.start_date = start_date
        self.insuree_chf_id = insuree_chf_id
        self.health_facility_code = health_facility_code
        self.end_date = end_date
        self.icd_code_1 = icd_code_1
        self.icd_code_2 = icd_code_2
        self.icd_code_3 = icd_code_3
        self.icd_code_4 = icd_code_4
        self.claim_admin_code = claim_admin_code
        self.visit_type = visit_type
        self.guarantee_no = guarantee_no
        self.comment = comment
        self.items = item_submits
        self.services = service_submits

    def _details_to_xmlelt(self, xmlelt):
        ET.SubElement(xmlelt, "ClaimDate").text = self.date.strftime("%d/%m/%Y")
        ET.SubElement(xmlelt, "HFCode").text = "%s" % self.health_facility_code
        if self.claim_admin_code:
            ET.SubElement(xmlelt, "ClaimAdmin").text = "%s" % self.claim_admin_code
        ET.SubElement(xmlelt, "ClaimCode").text = "%s" % self.code
        ET.SubElement(xmlelt, "CHFID").text = "%s" % self.insuree_chf_id
        ET.SubElement(xmlelt, "StartDate").text = self.start_date.strftime("%d/%m/%Y")
        if self.end_date:
            ET.SubElement(xmlelt, "EndDate").text = self.end_date.strftime("%d/%m/%Y")
        ET.SubElement(xmlelt, "ICDCode").text = "%s" % self.icd_code
        if self.comment:
            ET.SubElement(xmlelt, "Comment").text = "%s" % self.comment
        ET.SubElement(xmlelt, "Total").text = "%s" % self.total
        if self.icd_code_1:
            ET.SubElement(xmlelt, "ICDCode1").text = "%s" % self.icd_code_1
        if self.icd_code_2:
            ET.SubElement(xmlelt, "ICDCode2").text = "%s" % self.icd_code_2
        if self.icd_code_3:
            ET.SubElement(xmlelt, "ICDCode3").text = "%s" % self.icd_code_3
        if self.icd_code_4:
            ET.SubElement(xmlelt, "ICDCode4").text = "%s" % self.icd_code_4
        if self.visit_type:
            ET.SubElement(xmlelt, "VisitType").text = "%s" % self.visit_type
        if self.guarantee_no:
            ET.SubElement(xmlelt, "GuaranteeNo").text = "%s" % self.guarantee_no

    def add_elt_list_to_xmlelt(self, xmlelt, elts_name, elts):
        if elts and len(elts) > 0:
            elts_xml = ET.SubElement(xmlelt, elts_name)
            for item in elts:
                item.add_to_xmlelt(elts_xml)

    def add_to_xmlelt(self, xmlelt):
        details = ET.SubElement(xmlelt, "Details")
        self._details_to_xmlelt(details)
        self.add_elt_list_to_xmlelt(xmlelt, "Items", self.items)
        self.add_elt_list_to_xmlelt(xmlelt, "Services", self.services)

    def to_xml(self):
        claim_xml = ET.Element("Claim")
        self.add_to_xmlelt(claim_xml)
        return ET.tostring(claim_xml, encoding="utf-8", method="xml").decode()


@core.comparable
class ClaimSubmitError(Exception):
    ERROR_CODES = {
        -1: "Fatal Error",
        1: "Invalid HF Code",
        2: "Duplicate Claim Code",
        3: "Invalid Insuree CHFID",
        4: "End date is smaller than start date",
        5: "Invalid ICDCode",
        6: "Claimed amount is 0",
        7: "Invalid ItemCode",
        8: "Invalid ServiceCode",
        9: "Invalid Claim Admin",
        10: "Start date is later than the claim date",
        11: "End date is later than the claim date",
        12: "Claim date is in the future",
    }

    def __init__(self, code, msg=None):
        self.code = code
        self.msg = ClaimSubmitError.ERROR_CODES.get(
            self.code, msg or "Unknown exception"
        )

    def __str__(self):
        return "ClaimSubmitError %s: %s" % (self.code, self.msg)


# Entry (field) errors use the ClaimSubmitError codes, so that GraphQL and FHIR
# report the same code for the same mistake. They are not rejection reasons:
# the claim is not rejected, it is saved with Claim.STATUS_ERROR.
CLAIM_ENTRY_ERROR_DATE_TO_BEFORE_DATE_FROM = 4
CLAIM_ENTRY_ERROR_DATE_FROM_AFTER_DATE_CLAIMED = 10
CLAIM_ENTRY_ERROR_DATE_TO_AFTER_DATE_CLAIMED = 11
CLAIM_ENTRY_ERROR_DATE_CLAIMED_IN_FUTURE = 12


def _as_date(value):
    if isinstance(value, str):
        return datetime.date.fromisoformat(value[:10])
    if isinstance(value, datetime.datetime):
        return value.date()
    return value


def get_claim_field_errors(data):
    """
    Return the field errors of claim data, empty when there are none. Checked
    whenever a claim is entered or updated, through GraphQL or FHIR: a claim
    with field errors is saved with Claim.STATUS_ERROR rather than refused, so
    that what was entered is not lost for a typo.
    """
    date_from = _as_date(data.get("date_from"))
    date_to = _as_date(data.get("date_to"))
    date_claimed = _as_date(data.get("date_claimed"))
    # the care is given before it is claimed, and a claim is not made in
    # advance: the claim form enforces the same rule (OP-3250)
    failed = [
        (
            CLAIM_ENTRY_ERROR_DATE_TO_BEFORE_DATE_FROM,
            date_from and date_to and date_to < date_from,
        ),
        (
            CLAIM_ENTRY_ERROR_DATE_FROM_AFTER_DATE_CLAIMED,
            date_from and date_claimed and date_from > date_claimed,
        ),
        (
            CLAIM_ENTRY_ERROR_DATE_TO_AFTER_DATE_CLAIMED,
            date_to and date_claimed and date_to > date_claimed,
        ),
        (
            CLAIM_ENTRY_ERROR_DATE_CLAIMED_IN_FUTURE,
            date_claimed and date_claimed > datetime.date.today(),
        ),
    ]
    return [
        {"code": code, "message": ClaimSubmitError.ERROR_CODES[code]}
        for code, error in failed
        if error
    ]


def get_saved_claim_field_errors(claim):
    """Return the field errors of a saved claim, each with its uuid as detail."""
    errors = get_claim_field_errors(
        {
            "date_from": claim.date_from,
            "date_to": claim.date_to,
            "date_claimed": claim.date_claimed,
        }
    )
    for error in errors:
        error["detail"] = str(claim.uuid)
    return errors


def user_health_facilities(user, queryset):
    """
    The health facilities of `queryset` the user may file claims for: the location
    row security and, for a user holding CLAIM_ADMIN links, only the linked ones.
    """
    from location.models import LocationManager

    uba_filter = claim_admin_filter(user, prefix="")
    if uba_filter is not None:
        queryset = queryset.filter(uba_filter)
        if getattr(user._u, "health_facility_id", None):
            # the links replace the facility pinned on the claim administrator, as in
            # Claim.get_queryset; its location scope is that one facility's district
            return queryset
    return LocationManager().build_user_location_filter_query(user._u, queryset=queryset)


class ClaimSubmitService(object):

    def __init__(self, user):
        self.user = user

    def hf_scope_check(self, claim_submit: ClaimSubmit):
        self._validate_user_hf(claim_submit.health_facility_code)

    @register_service_signal("claim.enter_and_submit_claim")
    @transaction.atomic
    def enter_and_submit(
        self, claim: dict, rule_engine_validation: bool = True
    ) -> Claim:
        create_claim_service = ClaimCreateService(self.user)
        entered_claim = create_claim_service.enter_claim(claim)
        if entered_claim.status == Claim.STATUS_ERROR:
            # kept with its field errors, but not submitted
            return entered_claim
        submitted_claim, errors = self.submit_claim(
            entered_claim, rule_engine_validation
        )
        return submitted_claim

    @register_service_signal("claim.submit_claim")
    def submit_claim(self, claim: Claim, rule_engine_validation=True):
        """
        Submission based on the GQL SubmitClaimMutation.async_mutate
        """
        self._validate_submit_permissions(claim.health_facility)
        self._validate_user_hf(claim.health_facility.code)
        if claim.status != Claim.STATUS_ENTERED:
            # only Entered claims are submitted: a claim in Error must be
            # corrected first, and a claim already submitted is left as it is
            return claim, [
                {
                    "code": REJECTION_REASON_INVALID_CLAIM,
                    "message": _("claim.validation.claim_not_entered")
                    % {"code": claim.code},
                    "detail": str(claim.uuid),
                }
            ]
        claim.save_history()
        validation_errors = processing_claim(
            claim, self.user, False, rule_engine_validation
        )
        if validation_errors:
            return self.__submit_to_rejected(claim), validation_errors

        return self.__submit_to_checked(claim), []

    def _validate_submit_permissions(self, health_facility=None):
        if type(self.user) is AnonymousUser or not self.user.id:
            raise ValidationError(_("mutation.authentication_required"))
        # global right, or the UBA right on the claim's facility (CLAIM_ADMIN link)
        if not has_claim_perms(
            self.user, ClaimConfig.gql_mutation_submit_claims_perms, health_facility
        ):
            raise PermissionDenied(_("unauthorized"))

    def _validate_user_hf(self, hf_code):
        from location.models import HealthFacility

        hf = user_health_facilities(
            self.user, HealthFacility.filter_queryset().filter(code=hf_code)
        )
        if not hf and settings.ROW_SECURITY:
            raise ClaimSubmitError(
                "Invalid health facility code or health facility not allowed for user"
            )

    def __submit_to_rejected(self, claim: Claim):
        claim.audit_user_id_submit = self.user.id_for_audit
        claim.status = Claim.STATUS_REJECTED
        claim.save()
        return claim

    def __submit_to_checked(self, claim: Claim):
        claim.approved = approved_amount(claim)
        claim.audit_user_id_submit = self.user.id_for_audit
        claim.status = Claim.STATUS_CHECKED
        from core.utils import TimeUtils

        claim.submit_stamp = TimeUtils.now()
        claim.category = get_claim_category(claim)
        claim.save()
        return claim


def formatClaimService(s):
    return {
        "service": str(s.service),
        "quantity": s.qty_provided,
        "price": s.price_asked,
        "explanation": s.explanation,
    }


def formatClaimItem(i):
    return {
        "item": str(i.item),
        "quantity": i.qty_provided,
        "price": i.price_asked,
        "explanation": i.explanation,
    }


class ClaimReportService(object):
    def __init__(self, user):
        self.user = user

    def fetch(self, uuid):
        from .models import Claim

        queryset = Claim.get_queryset(Claim.objects.all(), self.user)
        claim = (
            queryset.select_related("health_facility")
            .select_related("insuree")
            .filter(uuid=uuid)
            .first()
        )
        if not claim:
            raise PermissionDenied(_("unauthorized"))
        return {
            "code": claim.code,
            "visitDateFrom": claim.date_from.isoformat() if claim.date_from else None,
            "visitDateTo": claim.date_to.isoformat() if claim.date_to else None,
            "claimDate": claim.date_claimed.isoformat() if claim.date_claimed else None,
            "healthFacility": str(claim.health_facility),
            "insuree": str(claim.insuree),
            "claimAdmin": str(claim.admin) if claim.admin else None,
            "icd": str(claim.icd),
            "icd1": str(claim.icd_1) if claim.icd_1 else None,
            "icd2": str(claim.icd_2) if claim.icd_2 else None,
            "icd3": str(claim.icd_3) if claim.icd_3 else None,
            "icd4": str(claim.icd_4) if claim.icd_4 else None,
            "guarantee": claim.guarantee_id,
            "visitType": claim.visit_type,
            "claimed": claim.claimed,
            "services": [formatClaimService(s) for s in claim.services.all()],
            "items": [formatClaimItem(i) for i in claim.items.all()],
        }


class ClaimCreateService:
    def __init__(self, user):
        self.user = user

    def _validate_user_hf(self, hf_id):
        from location.models import HealthFacility

        hf = user_health_facilities(
            self.user, HealthFacility.filter_queryset().filter(id=hf_id)
        )
        if not hf and settings.ROW_SECURITY:
            raise ValidationError(
                "Invalid health facility code or health facility not allowed for user"
            )

    @register_service_signal("claim.enter_claim")
    def enter_claim(self, claim: dict):
        """
        Implementation based on the GQL CreateClaimMutation.async_mutate
        """
        self._validate_permissions(claim.get("health_facility_id", None))
        self._validate_claim_fields(claim)
        self._validate_user_hf(claim.get("health_facility_id", None))
        self._ensure_entered_claim_fields(claim)
        if get_claim_field_errors(claim):
            claim["status"] = Claim.STATUS_ERROR
        claim = self._create_claim_from_dict(claim)
        return claim

    def _validate_permissions(self, health_facility=None):
        if type(self.user) is AnonymousUser or not self.user.id:
            raise ValidationError(_("mutation.authentication_required"))
        # global right, or the UBA right on the claim's facility (CLAIM_ADMIN link)
        if not has_claim_perms(
            self.user, ClaimConfig.gql_mutation_create_claims_perms, health_facility
        ):
            raise PermissionDenied(_("unauthorized"))

    def _validate_claim_fields(self, claim):
        if not claim.get("code"):
            raise ValidationError("Provided claim without code.")

        if Claim.objects.filter(code=claim["code"], validity_to__isnull=True).exists():
            raise ValidationError(f"Claim with code '{claim['code']}' already exists.")

    def _ensure_entered_claim_fields(self, claim_submit_data):
        claim_submit_data["audit_user_id"] = self.user.id_for_audit
        claim_submit_data["status"] = Claim.STATUS_ENTERED
        from core.utils import TimeUtils

        claim_submit_data["validity_from"] = TimeUtils.now()

    def _create_claim_from_dict(self, claim_submit_data):
        items = claim_submit_data.pop("items", [])
        services = claim_submit_data.pop("services", [])
        claim_submit_data.pop("service_item_set", [])
        claim_submit_data.pop("service_service_set", [])
        claim = Claim.objects.create(**claim_submit_data)
        self.__process_items(claim, items, services)
        claim.save()
        return claim

    def __process_items(self, claim, items, services):
        claimed = 0
        claimed += process_items_relations(self.user, claim, items)
        claimed += process_services_relations(self.user, claim, services)
        claim.claimed = claimed


def update_sum_claims(claim):

    service_asked = Subquery(
        ClaimItem.objects.filter(claim=OuterRef("pk"))
        .filter(legacy_id__isnull=True)
        .values("claim_id")
        .annotate(item_sum=Sum(F("price_asked") * F("qty_provided")))
        .values("item_sum")
        .order_by()[:1],
        output_field=FloatField(),
    )
    item_asked = Subquery(
        ClaimService.objects.filter(claim=OuterRef("pk"))
        .filter(legacy_id__isnull=True)
        .values("claim_id")
        .annotate(service_sum=Sum(F("price_asked") * F("qty_provided")))
        .values("service_sum")
        .order_by()[:1],
        output_field=FloatField(),
    )
    Claim.objects.filter(id=claim.id).update(
        claimed=Coalesce(item_asked, 0) + Coalesce(service_asked, 0)
    )


def check_unique_claim_code(code):
    if Claim.objects.filter(code=code, validity_to__isnull=True).exists():
        return [{"message": "Claim code %s already exists" % code}]
    return []


def reset_claim_before_update(claim):
    claim.date_to = None
    claim.icd_1 = None
    claim.icd_2 = None
    claim.icd_3 = None
    claim.icd_4 = None
    claim.guarantee_id = None
    claim.explanation = None
    claim.adjustment = None
    claim.json_ext = None


def __autogenerate_claim_code():
    module_name, function_name = "[undefined]", "[undefined]"
    try:
        claim_code_function = _get_autogenerating_func()
        return claim_code_function(ClaimConfig.autogenerated_claim_code_config)
    except ImportError as e:
        logger.error(
            f"Error: Could not import module '{module_name}' for claim code autogeneration"
        )
        raise e
    except AttributeError as e:
        logger.error(
            f"Error: Could not find function '{function_name}' in module '{module_name}' for claim code autogeneration"
        )
        raise e


def _get_autogenerating_func() -> Callable[[Dict], Callable]:
    module_name, function_name = ClaimConfig.autogenerate_func.rsplit(".", 1)
    module = importlib.import_module(module_name)
    return getattr(module, function_name)


def claim_create(data, user, autogenerate_code=False):
    restore = data.pop("restore", None)
    autogenerate_code = data.pop("autogenerate", None)
    if restore:
        data["restore"] = Claim.objects.filter(uuid=restore).first()

    if autogenerate_code:
        data["code"] = __autogenerate_claim_code()
    data["audit_user_id"] = user.id_for_audit
    claim = Claim()
    set_reduced_attr(claim, data, ["items", "services"])
    claim.save()
    claim_create_items_and_services(claim, data, user)
    return claim


def claim_update(claim, data, user):
    claim.save_history()
    # reset the non required fields
    # (each update is 'complete', necessary to be able to set 'null')
    reset_claim_before_update(claim)
    set_reduced_attr(claim, data, ["items", "services"])
    from core.utils import TimeUtils

    # an update is a new version of the claim (see dedrem_is_current)
    claim.validity_from = TimeUtils.now()
    claim.items.update(validity_to=TimeUtils.now())
    claim.services.update(validity_to=TimeUtils.now())
    claim_create_items_and_services(claim, data, user)
    return claim


def set_reduced_attr(obj, data, exclusions):
    for key in data:
        if key not in exclusions:
            setattr(obj, key, data[key])


def claim_create_items_and_services(claim, data, user):
    items = data.pop("items") if "items" in data else []
    services = data.pop("services") if "services" in data else []
    claimed = 0
    claimed += process_items_relations(user, claim, items)
    claimed += process_services_relations(user, claim, services)
    claim.claimed = claimed
    claim.save()


def update_or_create_claim(data, user):
    return save_claim(data, user)[0]


def save_claim(data, user):
    """
    Create or update a claim and return it with its field errors. A claim with
    field errors is saved in Error; saved again without, it goes back to Entered.
    """
    validate_claim_data(data, user)
    field_errors = get_claim_field_errors(data)
    claim_uuid = data.pop("uuid", None)
    # update_or_create(uuid=claim_uuid, ...)
    # doesn't work because of explicit attempt to set null to uuid!

    claim = (
        Claim.get_queryset(Claim.objects.all(), user).get(uuid=claim_uuid)
        if claim_uuid
        else None
    )
    if field_errors:
        data["status"] = Claim.STATUS_ERROR
    elif claim and claim.status == Claim.STATUS_ERROR:
        data["status"] = Claim.STATUS_ENTERED

    if claim:
        claim = claim_update(claim, data, user)
    else:
        claim = claim_create(data, user)
    for error in field_errors:
        error["detail"] = str(claim.uuid)
    return claim, field_errors


def validate_claim_data(data, user):
    services = data.get("services") if "services" in data else []
    incoming_code = data.get("code")
    claim_uuid = data.get("uuid", None)
    restore = data.get("restore", None)
    current_claim = (
        Claim.get_queryset(Claim.objects.all(), user).filter(uuid=claim_uuid).first()
        if claim_uuid
        else None
    )
    current_code = current_claim.code if current_claim else None

    if restore:
        restored_qs = Claim.get_queryset(Claim.objects.all(), user).filter(uuid=restore)
        restored_from_claim = restored_qs.first()
        # current rows only: the history rows an update or a submission leaves,
        # and the Error version of a corrected claim, are not restores
        restored_count = Claim.objects.filter(
            *Claim.filter_validity(), restore=restored_from_claim
        ).count()
        if not restored_qs.exists():
            raise ValidationError(_("mutation.restored_from_does_not_exist"))
        if not restored_from_claim.status == Claim.STATUS_REJECTED:
            raise ValidationError(_("mutation.cannot_restore_not_rejected_claim"))
        if not user.has_perms(ClaimConfig.gql_mutation_restore_claims_perms):
            raise ValidationError(_("mutation.no_restore_rights"))
        if (
            ClaimConfig.claim_max_restore
            and restored_count >= ClaimConfig.claim_max_restore
        ):
            raise ValidationError(
                _("mutation.max_restored_claim")
                % {"max_restore": ClaimConfig.claim_max_restore}
            )

    elif current_claim is not None and current_claim.status not in (
        Claim.STATUS_ERROR,
        Claim.STATUS_CHECKED,
        Claim.STATUS_ENTERED,
    ):
        raise ValidationError(_("mutation.claim_not_editable"))

    if not validate_number_of_additional_diagnoses(data):
        raise ValidationError(_("mutation.claim_too_many_additional_diagnoses"))

    if ClaimConfig.claim_validation_multiple_services_explanation_required:
        for service in services:
            if service["qty_provided"] > 1 and not service.get("explanation"):
                raise ValidationError(_("mutation.service_explanation_required"))

    if len(incoming_code) > ClaimConfig.max_claim_length:
        raise ValidationError(_("mutation.code_name_too_long"))

    if (
        not restore
        and current_code != incoming_code
        and check_unique_claim_code(incoming_code)
    ):
        raise ValidationError(_("mutation.code_name_duplicated"))


def validate_number_of_additional_diagnoses(incoming_data):
    additional_diagnoses_count = 0
    for key in incoming_data.keys():
        if key.startswith("icd_") and key.endswith("_id") and key != "icd_id":
            additional_diagnoses_count += 1

    return additional_diagnoses_count <= ClaimConfig.additional_diagnosis_number_allowed


def set_claim_submitted(claim, errors, user):
    try:
        claim.audit_user_id_submit = user.id_for_audit
        if errors:
            claim.status = Claim.STATUS_REJECTED
        else:
            claim.approved = approved_amount(claim)
            claim.status = Claim.STATUS_CHECKED
            from core.utils import TimeUtils

            claim.submit_stamp = TimeUtils.now()
            claim.category = get_claim_category(claim)
        claim.save()
        return []
    except Exception as exc:
        logger.debug(exc)
        return {
            "title": claim.code,
            "list": [
                {
                    "message": _("claim.mutation.failed_to_change_status_of_claim")
                    % {"code": claim.code},
                    "detail": claim.uuid,
                }
            ],
        }


#
def processing_claim(claim, user, is_process=False, validate=True):
    """
    Process a claim by validating it, assigning products, and handling deductions/remunerations.

    Args:
        claim: The claim object to process.
        user: The user performing the claim processing.
        is_process (bool, optional): If True, sets the claim as processed or valuated. Defaults to False.
        validate (bool, optional): If True, validates the claim and assigns products. Defaults to True.

    Returns:
        list: A list of errors encountered during processing. An empty list indicates successful processing.

    Notes:
        - A claim that is not checked yet (submission) is validated, products are
          assigned to its items and services, and its DedRem is computed.
        - A checked claim was validated at submission: on review delivery and on
          processing only its DedRem is recomputed, at the stage it reaches
          (reviewed, or processed with `is_process`, which writes the deducted and
          remunerated amounts). The recompute is skipped when nothing changed on
          the claim since its DedRem was written (dedrem_is_current); processing
          sets its stamps first, so it always recomputes.
        - When errors are found (e.g. invalid claim after review), the DedRem is
          deleted and the later claims that counted it are recalculated.
        - If `is_process` is True, updates the claim status to processed or valuated.
    """
    errors = []
    # Validation may store the new status, so remember the one stored before it.
    previous_status = (
        Claim.objects.filter(pk=claim.pk).values_list("status", flat=True).first()
    )
    target_date = get_claim_target_date(claim)
    if is_process:
        # processing is a stage change: stamp it before the DedRem is recomputed
        from core.utils import TimeUtils

        now = TimeUtils.now()
        claim.process_stamp = now
        claim.validity_from = now
    if claim.insuree is not None:
        policies = get_valid_policies_qs(claim.insuree.id, target_date)
    else:
        policies = None
    if validate and claim.status != Claim.STATUS_CHECKED:
        errors = validate_claim(
            claim,
            check_max=True,
            policies=policies,
            user=user,
            is_process=is_process,
            process_dedrem_opt=True
        )

        if len(errors) == 0:
            logger.debug(
                "ProcessClaimsMutation: claim %s validated without errors",
                claim.uuid,
            )
        else:
            logger.debug(
                "ProcessClaimsMutation: claim %s not validated, errors: %s",
                claim.uuid,
                str(errors)
            )
    elif claim.status == Claim.STATUS_CHECKED:
        if dedrem_is_current(claim):
            logger.debug("claim %s unchanged since its DedRem, not recomputed", claim.uuid)
        else:
            errors = process_dedrem(claim, user, is_process=is_process)
    if len(errors) > 0:
        # OMT-208 the claim is invalid. If there is a dedrem, we need to clear it (caused by a review)
        deleted_dedrems = delete_claim_dedrems(claim, user)
        if deleted_dedrems:
            logger.debug(
                f"Claim {claim.uuid} is invalid, we deleted its dedrem ({deleted_dedrems})"
            )
    if is_process:
        result = set_claim_processed_or_valuated(
            claim, errors, user, previous_status=previous_status
        )
        if isinstance(result, Claim):
            errors += []
        else:
            errors += result
    return errors


def dedrem_is_current(claim):
    """
    True when the claim has DedRem rows and all of them were written after the
    claim last changed: after max(validity_from, validity_from_review,
    submit_stamp, process_stamp). Its own recompute is then useless, since a
    DedRem only changes with the claim or with its previous claims, and the
    latter is handled by recalculate_later_dedrems.
    """
    rows = list(ClaimDedRem.objects.filter(claim_id=claim.id, *ClaimDedRem.filter_validity()))
    stamps = [
        stamp
        for stamp in (
            claim.validity_from,
            claim.validity_from_review,
            claim.submit_stamp,
            claim.process_stamp,
        )
        if stamp
    ]
    if not rows or not stamps:
        return False
    last_change = max(stamps)
    return all(row.validity_from > last_change for row in rows)


# refactor back compatibility
validate_and_process_dedrem_claim = processing_claim


# refactor back compatibility
def submit_claim(claim, user):
    return ClaimSubmitService(user).submit_claim(claim, user)[1]


@register_service_signal("claim.claim_valuated")
def set_claim_processed_or_valuated(claim, errors, user, previous_status=None):
    """
    Store a checked claim as processed or valuated, or as rejected if there are errors.

    Sends financial_events.claim_valuated when the claim becomes VALUATED.
    previous_status is the status stored before processing started; it is read
    from the database when not given.
    """
    try:
        if errors:
            claim.status = Claim.STATUS_REJECTED
        if claim.status == Claim.STATUS_CHECKED:
            claim.approved = approved_amount(claim)
            # A claim is processed before it is valuated: record the processing
            # date on both outcomes, keeping one that is already set.
            claim.date_processed = claim.date_processed or datetime.date.today()
            if with_relative_prices(claim):
                claim.status = Claim.STATUS_PROCESSED
                claim.process_stamp = datetime.datetime.now()
            else:
                claim.status = Claim.STATUS_VALUATED
                claim.valuated = claim.approved
            claim.audit_user_id_process = user.id_for_audit
            from core.utils import TimeUtils

            claim.process_stamp = TimeUtils.now()
        if claim.status == Claim.STATUS_VALUATED and claim.valuated is None:
            # A valuated claim always carries its valuated amount.
            claim.valuated = claim.approved
        with transaction.atomic():
            if previous_status is None:
                previous_status = (
                    Claim.objects.select_for_update()
                    .filter(pk=claim.pk)
                    .values_list("status", flat=True)
                    .first()
                )
            claim.save()
            if (
                claim.status == Claim.STATUS_VALUATED
                and previous_status != Claim.STATUS_VALUATED
            ):
                claim_valuated.send(
                    sender=Claim,
                    claim=claim,
                    amount=Decimal(str(claim.valuated)),
                    user=user,
                )
        return claim
    except Exception as ex:
        error = {
            "title": claim.code,
            "list": [
                {
                    "message": _("claim.mutation.failed_to_change_status_of_claim")
                    % {"code": claim.code},
                    "detail": claim.uuid,
                }
            ],
        }
        if hasattr(ex, "args") and len(ex.args) > 0:
            for arg in ex.args:

                error["list"].append(arg)
        return [error]


def details_with_relative_prices(details):
    return (
        details.filter(status=ClaimDetail.STATUS_PASSED)
        .filter(price_origin=ProductItemOrService.ORIGIN_RELATIVE)
        .exists()
    )


def with_relative_prices(claim):
    return details_with_relative_prices(claim.items) or details_with_relative_prices(
        claim.services
    )


def set_claims_status(uuids, field, status, audit_data=None, user=None, perms=None):
    """Set ``field`` to ``status`` on the claims named by ``uuids``.

    With a ``user``, only the claims that user may see are changed; the others
    are reported as not found. Without one (a system workflow such as claim
    sampling), every named claim is changed. With ``perms`` as well, only the claims
    on whose health facility the user may exercise them (globally, or through a
    CLAIM_ADMIN link and the UBA bag) are changed.
    """
    errors = []
    claims = Claim.objects.filter(uuid__in=uuids, *Claim.filter_validity())
    if user is not None:
        claims = Claim.get_queryset(claims, user)
        if perms:
            claims = restrict_to_claim_perms(claims, user, perms)
    remaining_uuid = list(set(map(str.upper, uuids)))
    for claim in claims:
        remaining_uuid.remove(claim.uuid.upper())
        try:
            claim.save_history()
            setattr(claim, field, status)
            # creating/cancelling feedback prompts
            if field == "feedback_status":
                if status == Claim.FEEDBACK_SELECTED:
                    create_feedback_prompt(claim, user)
                elif status in [Claim.FEEDBACK_NOT_SELECTED, Claim.FEEDBACK_BYPASSED]:
                    set_feedback_prompt_validity_to_to_current_date(claim.uuid)
            if audit_data:
                for k, v in audit_data.items():
                    setattr(claim, k, v)
            claim.save()
        except Exception as exc:
            errors += [
                {
                    "message": _("claim.mutation.failed_to_change_status_of_claim")
                    % {"code": claim.code}
                }
            ]
            if hasattr(exc, "messages") and len(exc.messages):
                for m in exc.messages:
                    errors.append({"message": m})
            elif hasattr(exc, "args") and len(exc.args):
                for m in exc.args:
                    errors.append({"message": m})
    if len(remaining_uuid):
        errors += [
            {
                "message": _("claim.validation.id_does_not_exist")
                % {"id": ",".join(remaining_uuid)}
            }
        ]

    return errors


def create_feedback_prompt(current_claim, user):

    feedback_prompt = {}
    from core.utils import TimeUtils

    feedback_prompt["feedback_prompt_date"] = TimeUtils.date()
    feedback_prompt["validity_from"] = TimeUtils.now()
    feedback_prompt["claim"] = current_claim
    villages = []
    if current_claim.insuree.current_village:
        villages.append(current_claim.insuree.current_village)
    if current_claim.insuree.family.location:
        villages.append(current_claim.insuree.family.location)
    officer = (
        Officer.objects.filter(
            *Officer.filter_validity(),
            officer_villages__location__in=villages,
            phone__isnull=False,
        )
        .exclude(phone__exact="")
        .first()
    )
    if not officer:
        bad_officer = Officer.objects.filter(
            *Officer.filter_validity(),
            officer_villages__location__in=villages,
        ).first()
        if bad_officer:
            msg = [" officer " + bad_officer.code + "has not phone setup"]
        else:
            msg = []
        raise RuntimeError(
            f"No officer with a phone number found for the insuree village code, \
            {', '.join([str(v.code) for v in villages])}",
            *msg,
        )

    feedback_prompt["officer_id"] = officer.id
    feedback_prompt["phone_number"] = officer.phone
    feedback_prompt["audit_user_id"] = user.id_for_audit
    FeedbackPrompt.objects.create(**feedback_prompt)


def set_feedback_prompt_validity_to_to_current_date(claim_uuid):
    try:
        claim = Claim.objects.get(uuid=claim_uuid).id
        feedback_prompt_id = FeedbackPrompt.objects.get(
            claim=claim, validity_to=None
        ).id
        from core.utils import TimeUtils

        current_feedback_prompt = FeedbackPrompt.objects.get(id=feedback_prompt_id)
        current_feedback_prompt.validity_to = TimeUtils.now()
        current_feedback_prompt.save()
    except ObjectDoesNotExist:
        return "No such feedback prompt exist."


DEDREM_SUM_FIELDS = (
    "ded_g",
    "ded_ip",
    "ded_op",
    "rem_g",
    "rem_ip",
    "rem_op",
    "rem_consult",
    "rem_surgery",
    "rem_delivery",
    "rem_hospitalization",
    "rem_antenatal",
)


def filter_claim_dedrems(
    user,
    claim_uuid=None,
    policy_uuid=None,
    insuree_uuid=None,
    status=None,
    date_to=None,
):
    """
    The live DedRem rows the user may see (ClaimDedRem.row_scope), filtered by
    claim, policy, insuree, statuses (ClaimDedRem.STATUS_*) and, with `date_to`,
    claims whose reference date is on or before it.
    """
    queryset = ClaimDedRem.objects.filter(*ClaimDedRem.filter_validity())
    if claim_uuid:
        queryset = queryset.filter(claim__uuid__iexact=str(claim_uuid))
    if policy_uuid:
        queryset = queryset.filter(policy__uuid__iexact=str(policy_uuid))
    if insuree_uuid:
        queryset = queryset.filter(insuree__uuid__iexact=str(insuree_uuid))
    if status:
        queryset = queryset.filter(status__in=status)
    if date_to:
        queryset = queryset.annotate(
            claim_target_date=Coalesce("claim__date_to", "claim__date_from")
        ).filter(claim_target_date__lte=date_to)
    return ClaimDedRem.get_queryset(queryset, user)


def sum_claim_dedrems(queryset):
    """Sums of DEDREM_SUM_FIELDS over the DedRem rows of `queryset`."""
    return queryset.aggregate(**{field: Sum(field) for field in DEDREM_SUM_FIELDS})


def update_claims_dedrems(uuids, user, claims=None):
    # We could do it in one query with filter(claim__uuid__in=uuids) but we'd loose the logging

    if not uuids and not claims:
        # Additional check, empty uuids results in transaction error if uuids are queryset of uuids.
        return []
    elif uuids:
        claims = Claim.get_queryset(Claim.objects.filter(uuid__in=uuids), user)
    errors = []

    remaining_uuid = list(map(UUID, uuids)) if uuids else []
    from core.utils import TimeUtils

    # earlier claims first, so a later claim counts them once they are settled; the
    # later claims outside the batch are recalculated once, when the batch ends
    with DedRemBatch(user):
        for claim in order_by_target_date(claims):
            if uuids:
                remaining_uuid.remove(UUID(claim.uuid))
            logger.debug(f"delivering review on {claim.uuid}, reprocessing dedrem ({user})")
            # review delivery is a stage change: stamp it before the DedRem is recomputed
            now = TimeUtils.now()
            claim.validity_from_review = now
            claim.validity_from = now
            claim.save()
            errors += processing_claim(claim, user, False)
    if len(remaining_uuid):
        errors.append(
            _("claim.validation.id_does_not_exist") % {"id": ",".join(remaining_uuid)}
        )
    return errors


def handle_claim_subscription_notification(sender, **kwargs):
    """
    Notify FHIR subscribers after a successful GraphQL claim creation.

    The FHIR module is optional, so its dependencies are imported only when
    this hook runs. Notification failures must not fail an otherwise successful
    claim mutation.
    """
    try:
        from api_fhir_r4.configurations.R4ClaimConfig import R4ClaimConfig
        from api_fhir_r4.converters.claimResponseConverter import (
            ClaimResponseConverter,
        )
        from api_fhir_r4.signals import notify_subscribers

        if not R4ClaimConfig.get_subscribe_claim_signal():
            logger.debug("Claim subscription is disabled, skipping notification")
            return

        mutation_data = kwargs.get("data", {})
        claim_code = mutation_data.get("code")
        user = kwargs.get("user")

        if not claim_code:
            logger.warning("No claim code found in mutation data for notification")
            return
        if not user:
            logger.warning("No user found in mutation data for notification")
            return

        claim = Claim.objects.filter(
            code=claim_code,
            validity_to__isnull=True,
        ).first()
        if not claim:
            logger.warning("Could not find created claim with code: %s", claim_code)
            return

        logger.info(
            "Processing subscription for claim %s on behalf of user %s",
            claim.uuid,
            user.username,
        )
        notify_subscribers(
            claim,
            ClaimResponseConverter(user=user),
            "Claim",
            None,
        )
    except Exception as e:
        logger.error("Error while processing Claim Subscription from web", exc_info=e)
