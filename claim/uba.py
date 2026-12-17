"""
User Business Access (UBA) for claims.

A claim administrator acts on the claims of the health facilities they hold a
``CLAIM_ADMIN`` link on (``core.UserBusinessAccess``). Core owns the link table, the
link-type registry and the two right bags (``RoleRight.uba``); this module only says
how a claim answers to that credential:

* **rows** - ``claim_admin_filter`` narrows a claim (or anything reaching a health
  facility) to the linked facilities; ``Claim.get_queryset`` applies it on top of the
  location row security;
* **rights** - ``has_claim_perms`` grants a right on one facility when it is in the
  global bag, or in the UBA bag with a ``CLAIM_ADMIN`` link on that facility
  (``User.has_perms(perms, access_requirements=...)``);
* **opening a search or a bulk mutation** - ``has_claim_perms_somewhere`` answers before
  any claim is known, ``restrict_to_claim_perms`` then keeps the claims of the facilities
  the right is granted on.

Everything degrades to the plain global check when core has no UBA support
(``core.uba_filters`` missing), so the module keeps working against an older core.
"""
try:  # defined in core.apps by core's UBA work; the literals are the same values
    from core.apps import CLAIM_ADMIN_UBA_LINK_TYPE
except ImportError:  # pragma: no cover - older core
    CLAIM_ADMIN_UBA_LINK_TYPE = "CLAIM_ADMIN"
try:
    from core.apps import HEALTH_FACILITY_MODEL
except ImportError:  # pragma: no cover - older core
    HEALTH_FACILITY_MODEL = "location.healthfacility"

try:
    from core import uba_filters
except ImportError:  # pragma: no cover - core without UBA
    uba_filters = None


def uba_available():
    return uba_filters is not None


def _core_user(user):
    """GraphQL hands an info object, REST and the services the user itself."""
    from graphql import GraphQLResolveInfo

    if isinstance(user, GraphQLResolveInfo):
        user = user.context.user
    return user


def claim_admin_health_facility_ids(user):
    """
    Primary keys of the health facilities `user` holds a valid CLAIM_ADMIN link on;
    an empty list when they hold none (or UBA is not available).
    """
    if not uba_available() or user is None or getattr(user, "is_anonymous", False):
        return []
    return uba_filters.business_access_object_ids(
        _core_user(user), CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL
    )


def claim_admin_filter(user, prefix="health_facility"):
    """
    The `Q` keeping the rows whose health facility (reached by `prefix`, '' for the
    facility itself) is one `user` holds a CLAIM_ADMIN link on, or None when the user
    holds no such link: the caller then keeps its usual row security unchanged.
    """
    object_ids = claim_admin_health_facility_ids(user)
    if not object_ids:
        return None
    return uba_filters.uba_filter_from_object_ids(object_ids, prefix=prefix)


def health_facility_access_requirements(health_facility):
    """
    The business map of a health facility for `User.has_perms`: the facility (object,
    primary key or uuid) under the CLAIM_ADMIN credential.
    """
    ref = getattr(health_facility, "uuid", health_facility)
    return [[HEALTH_FACILITY_MODEL, str(ref), CLAIM_ADMIN_UBA_LINK_TYPE]]


def has_claim_perms(user, perms, health_facility=None):
    """
    May `user` exercise `perms` on the claims of `health_facility` (an object, its
    primary key or its uuid)? Granted by the global bag, or - on that facility only - by
    the UBA bag with a valid CLAIM_ADMIN link on it.
    """
    user = _core_user(user)
    if user is None or getattr(user, "is_anonymous", False):
        return False
    if user.has_perms(perms):
        return True
    if not uba_available() or health_facility is None:
        return False
    return user.has_perms(
        perms, access_requirements=health_facility_access_requirements(health_facility)
    )


def has_claim_perms_on_claim(user, perms, claim_uuid=None, health_facility=None):
    """
    May `user` exercise `perms` on an existing claim (`claim_uuid`) and on the facility
    it is being saved for (`health_facility`)? Both must be granted, so a claim cannot
    be moved from or to a facility the user holds no right on. A claim the user cannot
    see is left to the caller (it reads as not found).
    """
    user = _core_user(user)
    if user is None or getattr(user, "is_anonymous", False):
        return False
    if user.has_perms(perms):
        return True
    facilities = [health_facility] if health_facility is not None else []
    if claim_uuid:
        from .models import Claim

        current = (
            Claim.objects.filter(uuid=str(claim_uuid), validity_to__isnull=True)
            .values_list("health_facility_id", flat=True)
            .first()
        )
        if current is not None:
            facilities.append(current)
    return bool(facilities) and all(
        has_claim_perms(user, perms, facility) for facility in facilities
    )


def has_claim_perms_somewhere(user, perms):
    """
    May `user` exercise `perms` on at least one health facility? The check opening a
    claim search or a bulk mutation, before any claim is known: the global bag, or the
    UBA bag with at least one CLAIM_ADMIN link. The rows are then narrowed by
    `Claim.get_queryset` / `restrict_to_claim_perms`, so it grants nothing more.
    """
    user = _core_user(user)
    if user is None or getattr(user, "is_anonymous", False):
        return False
    if not uba_available():
        return user.has_perms(perms)
    return uba_filters.has_perms_somewhere(user, perms, CLAIM_ADMIN_UBA_LINK_TYPE)


def restrict_to_claim_perms(queryset, user, perms):
    """
    Keep the claims of `queryset` on whose health facility `user` may exercise `perms`
    (see `has_claim_perms`). A user holding them globally keeps the whole queryset;
    otherwise each distinct facility is checked once.
    """
    user = _core_user(user)
    if user.has_perms(perms):
        return queryset
    hf_ids = set(queryset.order_by().values_list("health_facility_id", flat=True).distinct())
    allowed = [hf_id for hf_id in hf_ids if hf_id is not None and has_claim_perms(user, perms, hf_id)]
    return queryset.filter(health_facility_id__in=allowed)
