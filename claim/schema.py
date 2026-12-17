import graphene
from enum import Enum
import logging
from core.models import Officer, MutationLog
from insuree.apps import InsureeConfig
from insuree.models import Insuree
from .services import check_unique_claim_code, handle_claim_subscription_notification
from core.schema import (
    signal_mutation_module_validate,
    signal_mutation_module_after_mutating,
)
from django.db.models import OuterRef, Subquery, Avg, Q
import graphene_django_optimizer as gql_optimizer
from core.schema import OrderedDjangoFilterConnectionField, OfficerGQLType
from .models import ClaimMutation, Claim, ClaimAttachment
from django.utils.translation import gettext as _
from graphene_django.filter import DjangoFilterConnectionField
from django.core.exceptions import PermissionDenied
from .apps import ClaimConfig
from .uba import has_claim_perms_somewhere

# We do need all queries and mutations in the namespace here.
from location.schema import HealthFacilityGQLType
from .gql_queries import (
    ClaimAttachmentTypeGQLType,
    ClaimGQLType,
    ClaimAttachmentGQLType,
    ClaimDedRemGQLType,
    ClaimDedRemStatusEnum,
    ClaimDedRemSumGQLType,
)
from .services import filter_claim_dedrems, sum_claim_dedrems
from graphene_django import DjangoConnectionField
from django.core.exceptions import ValidationError
from .gql_mutations import (
    DeleteClaimsMutation,
    ProcessClaimsMutation,
    SkipClaimsReviewMutation,
    BypassClaimsReviewMutation,
    DeliverClaimsReviewMutation,
    SaveClaimReviewMutation,
    SelectClaimsForReviewMutation,
    SkipClaimsFeedbackMutation,
    BypassClaimsFeedbackMutation,
    DeliverClaimFeedbackMutation,
    SelectClaimsForFeedbackMutation,
    SubmitClaimsMutation,
    DeleteAttachmentMutation,
    UpdateAttachmentMutation,
    CreateAttachmentMutation,
    UpdateClaimMutation,
    CreateClaimMutation,
)

logger = logging.getLogger(__name__)


class Query(graphene.ObjectType):
    claims = OrderedDjangoFilterConnectionField(
        ClaimGQLType,
        diagnosisVariance=graphene.Int(),
        code_is_not=graphene.String(),
        orderBy=graphene.List(of_type=graphene.String),
        items=graphene.List(of_type=graphene.String),
        services=graphene.List(of_type=graphene.String),
        json_ext=graphene.JSONString(),
        attachment_status=graphene.Int(required=False),
        care_type=graphene.String(required=False),
        show_restored=graphene.Boolean(required=False),
    )

    claim = graphene.Field(ClaimGQLType, id=graphene.Int(), uuid=graphene.UUID())

    claim_attachments = DjangoFilterConnectionField(ClaimAttachmentGQLType)

    claim_officers = DjangoFilterConnectionField(
        OfficerGQLType, search=graphene.String()
    )

    insuree_name_by_chfid = graphene.String(chfId=graphene.String(required=True))

    validate_claim_code = graphene.Field(
        graphene.Boolean,
        claim_code=graphene.String(required=True),
        description="Checks that the specified claim code is unique.",
    )
    fsp_from_claim = graphene.Field(
        HealthFacilityGQLType,
        insuree_code=graphene.String(required=True),
        date_claimed=graphene.Date(required=True),
        description="Return FSP of insuree during creation of the claim.",
    )

    claim_with_same_diagnosis = OrderedDjangoFilterConnectionField(
        ClaimGQLType,
        icd=graphene.String(required=True),
        chfid=graphene.String(required=True),
        description="Return last claim (date claimed) with identical diagnosis for given insuree.",
    )

    claim_attachment_type = DjangoFilterConnectionField(ClaimAttachmentTypeGQLType)

    claim_history = OrderedDjangoFilterConnectionField(
        ClaimGQLType,
        claim_uuid=graphene.String(required=True),
        diagnosisVariance=graphene.Int(),
        code_is_not=graphene.String(),
        orderBy=graphene.List(of_type=graphene.String),
        items=graphene.List(of_type=graphene.String),
        services=graphene.List(of_type=graphene.String),
        json_ext=graphene.JSONString(),
        attachment_status=graphene.Int(required=False),
        care_type=graphene.String(required=False),
        show_restored=graphene.Boolean(required=False),
        rejection_code=graphene.Int(required=False)
    )

    claim_ded_rems = DjangoConnectionField(
        ClaimDedRemGQLType,
        claim_uuid=graphene.String(),
        policy_uuid=graphene.String(),
        insuree_uuid=graphene.String(),
        status=graphene.List(ClaimDedRemStatusEnum),
        description="Live DedRem rows of a claim, a policy or an insuree "
        "(at least one of claimUuid, policyUuid, insureeUuid).",
    )
    claim_ded_rem_sum = graphene.Field(
        ClaimDedRemSumGQLType,
        policy_uuid=graphene.String(required=True),
        insuree_uuid=graphene.String(),
        status=graphene.List(ClaimDedRemStatusEnum),
        date_to=graphene.Date(),
        description="Sums of the live DedRem rows of a policy, optionally of one "
        "insuree, some statuses, and claims whose reference date is on or before dateTo.",
    )

    @staticmethod
    def _dedrem_statuses(status):
        # graphene 2 passes the enum values, graphene 3 the enum members
        return [getattr(s, "value", s) for s in status] if status else None

    def resolve_claim_ded_rems(self, info, status=None, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        filters = {
            key: kwargs.get(key)
            for key in ("claim_uuid", "policy_uuid", "insuree_uuid")
            if kwargs.get(key)
        }
        if not filters:
            raise ValidationError(_("claim.dedrem.filter_required"))
        return filter_claim_dedrems(
            info, status=Query._dedrem_statuses(status), **filters
        )

    def resolve_claim_ded_rem_sum(
        self, info, policy_uuid, insuree_uuid=None, status=None, date_to=None
    ):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        return sum_claim_dedrems(
            filter_claim_dedrems(
                info,
                policy_uuid=policy_uuid,
                insuree_uuid=insuree_uuid,
                status=Query._dedrem_statuses(status),
                date_to=date_to,
            )
        )

    def resolve_insuree_name_by_chfid(self, info, **kwargs):
        # A nationwide lookup: it queries Insuree by CHFID with no location filter, so
        # any CHFID resolves to that insuree's name wherever they live. That is the
        # enquiry, and it now takes the right that names it (101105). It used to be
        # reachable with "create claim" or "update claim", which are about claims, not
        # about reading the whole insuree register - so every claim clerk had it by
        # default.
        #
        # The right is InsureeConfig's, not ClaimConfig's: the data exposed is insuree
        # data, and this resolver is only one of the places that could ask for it.
        if not info.context.user.has_perms(
            InsureeConfig.gql_query_insuree_inquire_perms
        ):
            raise PermissionDenied(_("unauthorized"))
        chf_id = kwargs.get("chfId")
        insuree = (
            Insuree.objects.filter(validity_to__isnull=True, chf_id=chf_id)
            .values("last_name", "other_names")
            .first()
        )
        if insuree:
            insuree_name = f"{insuree['other_names']} {insuree['last_name']}"
        else:
            insuree_name = ""
        return insuree_name

    def resolve_validate_claim_code(self, info, **kwargs):
        if not has_claim_perms_somewhere(info.context.user, ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        errors = check_unique_claim_code(code=kwargs["claim_code"])
        return False if errors else True

    def resolve_claim(self, info, id=None, uuid=None, **kwargs):
        if not has_claim_perms_somewhere(info.context.user, ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))

        # A plain Field gets no queryset hook from graphene, so the lookup goes
        # through the model's row security itself. A claim outside the user's
        # scope resolves to null, exactly like one that does not exist, so the
        # answer does not reveal which ids exist elsewhere.
        if id is not None:
            lookup = {"id": id}
        elif uuid is not None:
            lookup = {"uuid": uuid}
        else:
            return None
        return Claim.get_queryset(Claim.objects.all(), info).filter(**lookup).first()

    def resolve_claims(self, info, **kwargs):
        class AttachmentStatusEnum(Enum):
            NONE = 0
            WITH = 1
            WITHOUT = 2

        if not has_claim_perms_somewhere(info.context.user, ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        query = Claim.objects
        filters = []

        show_restored = kwargs.get("show_restored", None)
        if show_restored:
            filters.append(Q(restore__isnull=False))

        items = kwargs.get("items", None)
        services = kwargs.get("services", None)

        if items:
            filters.append(Q(items__item__code__in=items))

        if services:
            filters.append(Q(services__service__code__in=services))

        attachment_status = kwargs.get("attachment_status", 0)
        if attachment_status == AttachmentStatusEnum.WITH.value:
            filters.append(Q(attachments__isnull=False))
        elif attachment_status == AttachmentStatusEnum.WITHOUT.value:
            filters.append(Q(attachments__isnull=True))

        care_type = kwargs.get("care_type", None)

        if care_type:
            filters.append(Q(care_type=care_type))

        json_ext = kwargs.get("json_ext", None)

        if json_ext:
            filters.append(Q(json_ext__jsoncontains=json_ext))
        variance = kwargs.get("diagnosisVariance", None)
        if variance:
            from core import datetime, datetimedelta

            last_year = datetime.date.today() + datetimedelta(years=-1)
            diag_avg = (
                Claim.objects.filter(*Claim.filter_validity(**kwargs))
                .filter(date_claimed__gt=last_year)
                .values("icd__code")
                .filter(icd__code=OuterRef("icd__code"))
                .annotate(diag_avg=Avg("approved"))
                .values("diag_avg")
            )
            variance_filter = Q(claimed__gt=(1 + variance / 100) * Subquery(diag_avg))
            if not ClaimConfig.gql_query_claim_diagnosis_variance_only_on_existing:
                diags = (
                    Claim.objects.filter(*Claim.filter_validity(**kwargs))
                    .filter(date_claimed__gt=last_year)
                    .values("icd__code")
                    .distinct()
                )
                variance_filter = Q(variance_filter | ~Q(icd__code__in=diags))
            filters.append(variance_filter)
        # filtered already in get_queryser
        # query = query.filter(
        #   LocationManager().build_user_location_filter_query(
        #       info.context.user._u, prefix='health_facility__location'
        #   )
        # )
        code_is_not = kwargs.get("code_is_not", None)

        if len(filters):
            query = query.filter(*filters)
        if code_is_not:
            query = query.exclude(code=code_is_not)

        if len(filters) == 0 and not code_is_not:
            query = query.all()
        return gql_optimizer.query(query, info)

    def resolve_claim_attachments(self, info, **kwargs):
        if not has_claim_perms_somewhere(info.context.user, ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))
        return ClaimAttachment.get_queryset(ClaimAttachment.objects.all(), info)

    # `claimAttachmentType` had neither a resolver nor a `get_queryset` on its type:
    # the field was exposed with no verification at all, including to an anonymous
    # caller. Reference data (attachment types), so the impact is low, but it is a
    # complete absence of any check on an entry point. Same right as
    # `resolve_claim_attachments` just above; returning `None` lets graphene use the
    # default manager, so only the check is added.
    def resolve_claim_attachment_type(self, info, **kwargs):
        if not has_claim_perms_somewhere(info.context.user, ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))

    def resolve_claim_officers(self, info, search=None, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claim_officers_perms):
            raise PermissionDenied(_("unauthorized"))

        qs = Officer.objects

        if search is not None:
            qs = qs.filter(
                Q(code__icontains=search)
                | Q(last_name__icontains=search)
                | Q(other_names__icontains=search)
            )
        return qs

    def resolve_fsp_from_claim(self, info, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claim_officers_perms):
            raise PermissionDenied(_("unauthorized"))
        result = (
            Insuree.objects.filter(
                chf_id=kwargs["insuree_code"],
                *Insuree.filter_validity(validity=kwargs["date_claimed"]),
            )
            .first()
            .health_facility
        )
        return result

    def resolve_claim_with_same_diagnosis(self, info, **kwargs):
        if not info.context.user.has_perms(ClaimConfig.gql_query_claim_officers_perms):
            raise PermissionDenied(_("unauthorized"))

        qs = Claim.objects.filter(
            icd__code=kwargs["icd"],
            icd__validity_to__isnull=True,
            insuree__chf_id=kwargs["chfid"],
            insuree__validity_to__isnull=True,
            validity_to__isnull=True,
        ).order_by("date_claimed")
        return qs

    def resolve_claim_history(self, info, **kwargs):
        claim_uuid = kwargs.get('claim_uuid')

        if not has_claim_perms_somewhere(info.context.user, ClaimConfig.gql_query_claims_perms):
            raise PermissionDenied(_("unauthorized"))

        # History rows are superseded (validity_to set), so Claim.get_queryset,
        # which keeps current rows only, cannot filter them directly. The history
        # of a claim is visible when the claim itself is: scope the current claim
        # and follow legacy_id from there. ClaimGQLType.get_queryset leaves this
        # field alone for the same reason.
        current_claim = Claim.get_queryset(Claim.objects.all(), info).filter(uuid=claim_uuid)
        query = Claim.objects.filter(
            legacy_id=Subquery(current_claim.values('id')),
            validity_to__isnull=False
        )

        filters = []

        if "care_type" in kwargs and kwargs["care_type"]:
            filters.append(Q(care_type=kwargs["care_type"]))

        if "attachment_status" in kwargs:
            status = kwargs["attachment_status"]
            if status == 1:  # WITH
                filters.append(Q(attachments__isnull=False))
            elif status == 2:  # WITHOUT
                filters.append(Q(attachments__isnull=True))

        if "code_is_not" in kwargs and kwargs["code_is_not"]:
            filters.append(~Q(code=kwargs["code_is_not"]))

        if filters:
            query = query.filter(*filters).distinct()

        # A history with no order is not a history: these rows were coming back
        # in whatever order the database happened to hold them, so the same
        # query could return the versions either way round. Oldest supersession
        # first, which is how a timeline reads; `orderBy` still overrides it.
        # This is what made test_claim_history_query pass or fail depending on
        # the order the test suite happened to run in (OP-3198).
        query = query.order_by("validity_to")

        return gql_optimizer.query(query, info)


class Mutation(graphene.ObjectType):
    create_claim = CreateClaimMutation.Field()
    update_claim = UpdateClaimMutation.Field()
    create_claim_attachment = CreateAttachmentMutation.Field()
    update_claim_attachment = UpdateAttachmentMutation.Field()
    delete_claim_attachment = DeleteAttachmentMutation.Field()
    submit_claims = SubmitClaimsMutation.Field()
    select_claims_for_feedback = SelectClaimsForFeedbackMutation.Field()
    deliver_claim_feedback = DeliverClaimFeedbackMutation.Field()
    bypass_claims_feedback = BypassClaimsFeedbackMutation.Field()
    skip_claims_feedback = SkipClaimsFeedbackMutation.Field()
    select_claims_for_review = SelectClaimsForReviewMutation.Field()
    save_claim_review = SaveClaimReviewMutation.Field()
    deliver_claims_review = DeliverClaimsReviewMutation.Field()
    bypass_claims_review = BypassClaimsReviewMutation.Field()
    skip_claims_review = SkipClaimsReviewMutation.Field()
    process_claims = ProcessClaimsMutation.Field()
    delete_claims = DeleteClaimsMutation.Field()


def on_claim_mutation(sender, **kwargs):
    uuids = kwargs["data"].get("uuids", [])
    if not uuids:
        uuid = kwargs["data"].get("claim_uuid", None)
        uuids = [uuid] if uuid else []
    if not uuids:
        return []
    impacted_claims = Claim.objects.filter(uuid__in=uuids).all()
    for claim in impacted_claims:
        ClaimMutation.objects.create(claim=claim, mutation_id=kwargs["mutation_log_id"])
    return []


def on_claim_after_mutation(sender, **kwargs):
    if kwargs.get("error_messages", None):
        return []
    elif kwargs.get("mutation_class", None) != "CreateClaimMutation":
        return []
    if "data" in kwargs and kwargs["data"].get("autogenerate"):
        try:
            mutation_client_id = kwargs.get("data")["client_mutation_id"]
            mutation_log = MutationLog.objects.filter(
                client_mutation_id=mutation_client_id
            ).first()
            mutation_log.client_mutation_label = kwargs["data"]["client_mutation_label"]
            mutation_log.autogenerated_code = kwargs["data"]["code"]
            mutation_log.save()
        except KeyError as e:
            logger.error(
                "Client Mutation ID not found in claim signal after mutation, error: ",
                e,
            )
    handle_claim_subscription_notification(sender, **kwargs)
    return []


def bind_signals():
    signal_mutation_module_validate["claim"].connect(on_claim_mutation)
    signal_mutation_module_after_mutating["claim"].connect(on_claim_after_mutation)
