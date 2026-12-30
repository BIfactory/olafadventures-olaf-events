"""Odvozené role OLAF Events pro dostupnost skillů.

Nevznikají žádné nové role; každá role je dotaz nad existujícími daty.
"""
from __future__ import annotations

from django.db.models import Q

from events.models import RSVP, Event
from workspaces.models import WorkspaceMember

from .events_domain import DOMAIN_CODE
from .events_tools import active_managed_workspace_ids
from .roles import Role, register_role

# Účastník = platná přihláška (potvrzená, na čekací listině, čeká na schválení).
# Odmítnutí (no), nezávazný zájem (maybe) ani zrušení roli nedávají.
PARTICIPANT_STATUSES = (RSVP.STATUS_YES, RSVP.STATUS_WAITLIST, RSVP.STATUS_PENDING_APPROVAL)


def _is_participant(user) -> bool:
    return RSVP.objects.filter(
        user=user, event__deleted_at__isnull=True, status__in=PARTICIPANT_STATUSES
    ).exists()


def _is_organizer(user) -> bool:
    managed = active_managed_workspace_ids(user)
    return Event.objects.filter(
        Q(workspace_id__in=managed) | Q(collaborators__user=user)
    ).exists()


def _is_community_admin(user) -> bool:
    return WorkspaceMember.objects.filter(
        user=user,
        status=WorkspaceMember.STATUS_ACTIVE,
        role__in=[WorkspaceMember.ROLE_OWNER, WorkspaceMember.ROLE_ADMIN],
        workspace__is_personal=False,
    ).exists()


PARTICIPANT = register_role(
    Role("participant", "Účastník (přihláška na akci)", _is_participant, domain=DOMAIN_CODE)
)
ORGANIZER = register_role(Role("organizer", "Organizátor (spravuje akci)", _is_organizer, domain=DOMAIN_CODE))
COMMUNITY_ADMIN = register_role(
    Role("community_admin", "Správce komunity (vlastník nebo správce)", _is_community_admin, domain=DOMAIN_CODE)
)
