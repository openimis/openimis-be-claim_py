import base64
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from report.services import ReportService
from .services import ClaimReportService
from .reports import claim
from .apps import ClaimConfig
from .models import Claim, ClaimAttachment
from .uba import has_claim_perms, has_claim_perms_somewhere
from django.utils.translation import gettext as _
import core


@api_view(["GET"])
def print(request):
    # global right, or the UBA right on the claim's facility (CLAIM_ADMIN link)
    if not has_claim_perms_somewhere(request.user, ClaimConfig.claim_print_perms):
        raise PermissionDenied(_("unauthorized"))
    health_facility_id = (
        Claim.get_queryset(Claim.objects.all(), request.user)
        .filter(uuid=request.GET["uuid"])
        .values_list("health_facility_id", flat=True)
        .first()
    )
    if health_facility_id is not None and not has_claim_perms(
        request.user, ClaimConfig.claim_print_perms, health_facility_id
    ):
        raise PermissionDenied(_("unauthorized"))
    report_service = ReportService(request.user)
    report_data_service = ClaimReportService(request.user)
    data = report_data_service.fetch(request.GET["uuid"])
    return report_service.process("claim_claim", data, claim.template)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def attach(request):
    # global right, or the UBA right on the claim's facility (CLAIM_ADMIN link)
    if not has_claim_perms_somewhere(request.user, ClaimConfig.gql_query_claims_perms):
        raise PermissionDenied(_("unauthorized"))
    queryset = ClaimAttachment.get_queryset(
        ClaimAttachment.objects.filter(*core.filter_validity()), request.user
    )
    attachment = queryset.filter(id=request.GET["id"]).first()
    if not attachment or not has_claim_perms(
        request.user, ClaimConfig.gql_query_claims_perms, attachment.claim.health_facility_id
    ):
        raise PermissionDenied(_("unauthorized"))

    if ClaimConfig.claim_attachments_root_path and attachment.url is None:
        response = HttpResponse(status=404)
        return response

    if not ClaimConfig.claim_attachments_root_path and attachment.document is None:
        response = HttpResponse(status=404)
        return response

    response = HttpResponse(
        content_type=(
            "application/x-binary" if attachment.mime is None else attachment.mime
        )
    )
    response["Content-Disposition"] = "attachment; filename=%s" % attachment.filename
    if ClaimConfig.claim_attachments_root_path:
        f = open(
            "%s/%s" % (ClaimConfig.claim_attachments_root_path, attachment.url), "rb"
        )
        response.write(f.read())
        f.close()
    else:
        response.write(base64.b64decode(attachment.document))
    return response
