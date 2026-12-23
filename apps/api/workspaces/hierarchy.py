"""Odvozené (efektivní) členství v nadřazené komunitě.

Aktivní člen podřízené komunity má členský přístup do *veřejné*
nadřazené komunity, aniž by vznikal další záznam ``WorkspaceMember``.
Odvozené členství se počítá vždy znovu ze stávajících dat, takže zaniká
samo — odchodem z podřízené komunity (pokud nezbývá jiná aktivní vazba)
nebo odpojením podřízené komunity.

Pravidla:
- jen přes schválené (aktivní) vazby ``parent_community``, všechny
  úrovně (``crm_hierarchy.active_descendant_ids``),
- jen do veřejné komunity; neveřejné a soukromé komunity mají dál
  jen svůj schvalovací mechanismus,
- jen z aktivního členství v podřízené komunitě,
- kdo má v nadřazené komunitě vlastní záznam, odvozené členství nemá:
  aktivní je přímým členem, čekající, zamítnutý nebo odebraný (removed)
  se tím nepřebíjí,
- odvozené členství nikdy nenese roli správce ani vlastníka.
"""
from __future__ import annotations

from .crm_hierarchy import MAX_DEPTH, active_descendant_ids
from .models import Workspace, WorkspaceMember


def _eligible(workspace: Workspace) -> bool:
    return workspace.visibility == Workspace.VISIBILITY_PUBLIC


def derived_member_ids(workspace: Workspace) -> set[int]:
    """ID uživatelů s odvozeným členstvím v ``workspace``."""
    if not _eligible(workspace):
        return set()
    child_ids = active_descendant_ids(workspace)
    if not child_ids:
        return set()
    ids = set(
        WorkspaceMember.objects.filter(
            workspace_id__in=child_ids, status=WorkspaceMember.STATUS_ACTIVE
        ).values_list("user_id", flat=True)
    )
    if not ids:
        return ids
    own = set(
        WorkspaceMember.objects.filter(
            workspace=workspace, user_id__in=ids
        ).values_list("user_id", flat=True)
    )
    return ids - own


def is_derived_member(user, workspace: Workspace) -> bool:
    """Má ``user`` v ``workspace`` odvozené členství?"""
    if not user or not user.is_authenticated or not _eligible(workspace):
        return False
    if WorkspaceMember.objects.filter(workspace=workspace, user=user).exists():
        return False
    child_ids = active_descendant_ids(workspace)
    if not child_ids:
        return False
    return WorkspaceMember.objects.filter(
        workspace_id__in=child_ids,
        user=user,
        status=WorkspaceMember.STATUS_ACTIVE,
    ).exists()


def derived_workspaces_for_user(user) -> list[Workspace]:
    """Veřejné nadřazené komunity, kde má ``user`` odvozené členství.

    Stoupá od komunit, kde je uživatel aktivním členem, přes aktivní
    vazby nahoru (všechny úrovně). Mezilehlé neveřejné a soukromé
    komunity se jen překračují — samy se nevracejí. Komunity, kde má
    uživatel vlastní záznam (jakýkoli stav), se vynechávají.
    """
    if not user or not user.is_authenticated:
        return []
    own = set(
        WorkspaceMember.objects.filter(user=user).values_list("workspace_id", flat=True)
    )
    start = list(
        Workspace.objects.filter(
            members__user=user, members__status=WorkspaceMember.STATUS_ACTIVE
        ).select_related("parent_community")
    )
    found: dict[int, Workspace] = {}
    for ws in start:
        seen = {ws.pk}
        cur = ws
        depth = 0
        while (
            cur.parent_community_id
            and cur.parent_link_status == Workspace.PARENT_LINK_ACTIVE
            and depth < MAX_DEPTH
        ):
            parent = cur.parent_community
            if parent.pk in seen:
                break
            seen.add(parent.pk)
            if (
                _eligible(parent)
                and not parent.is_personal
                and parent.pk not in own
            ):
                found[parent.pk] = parent
            cur = parent
            depth += 1
    return sorted(found.values(), key=lambda w: w.name)
