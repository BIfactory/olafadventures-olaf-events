"""Odvozené členství v nadřazené komunitě (workspaces.hierarchy).

Fiktivní uživatelé a komunity, izolovaná testovací DB.

Hierarchie v testech::

    rodic (veřejná) ──(active)── dite ──(active)── vnouce
         ├──────────(active)── sourozenec
         └──────────(pending)── cekajici
    soukroma (soukromá) ──(active)── dite-soukrome
    neverejna (unlisted) ──(active)── dite-neverejne
"""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from events.models import Event
from events.notifications import notify_event_available_in_workspaces
from notifications.models import Notification

from .hierarchy import derived_member_ids, is_derived_member
from .models import Workspace, WorkspaceMember

M = WorkspaceMember
ACTIVE = Workspace.PARENT_LINK_ACTIVE


def _user(tag: str, **kw) -> User:
    return User.objects.create_user(
        email=f"{tag}@example.test", password="pass-abcdef-1234",
        first_name=tag.capitalize(), last_name="Testová", email_verified=True, **kw,
    )


def _ws(slug, owner, parent=None, link=ACTIVE, visibility=Workspace.VISIBILITY_PUBLIC):
    ws = Workspace.objects.create(
        slug=slug, name=slug.title(), parent_community=parent,
        parent_link_status=link if parent else "", visibility=visibility,
    )
    M.objects.create(workspace=ws, user=owner, role=M.ROLE_OWNER)
    return ws


def _member(ws, user, role=M.ROLE_MEMBER, status=M.STATUS_ACTIVE):
    return M.objects.create(workspace=ws, user=user, role=role, status=status)


def _event(ws, slug, *, status=Event.STATUS_PUBLISHED, visibility=Event.VISIBILITY_PUBLIC):
    starts = timezone.now() + timedelta(days=20)
    return Event.objects.create(
        workspace=ws, slug=slug, title=slug, starts_at=starts,
        ends_at=starts + timedelta(hours=4), status=status,
        visibility=visibility, location_text="Testov",
    )


def _notified(event) -> list[int]:
    return sorted(
        Notification.objects.filter(
            kind=Notification.KIND_EVENT_AVAILABLE, payload__event_id=event.pk
        ).values_list("recipient_id", flat=True)
    )


class Base(TestCase):
    def setUp(self):
        self.owner = _user("vlastnik-rodice")
        self.child_owner = _user("vlastnik-ditete")
        self.parent = _ws("rodic", self.owner)
        self.child = _ws("dite", self.child_owner, parent=self.parent)
        self.grandchild = _ws("vnouce", self.child_owner, parent=self.child)
        self.sibling = _ws("sourozenec", self.child_owner, parent=self.parent)
        self.pending_child = _ws(
            "cekajici", self.child_owner, parent=self.parent, link=Workspace.PARENT_LINK_PENDING
        )

        self.child_member = _user("clen-ditete")
        _member(self.child, self.child_member)
        self.deep = _user("clen-vnoucete")
        _member(self.grandchild, self.deep)
        self.two_children = _user("clen-dvou")      # člen dítěte i sourozence
        _member(self.child, self.two_children)
        _member(self.sibling, self.two_children)
        self.direct = _user("primy")                  # přímý člen rodiče i člen dítěte
        _member(self.parent, self.direct)
        _member(self.child, self.direct)
        self.removed_in_parent = _user("odebrany-v-rodici")
        _member(self.child, self.removed_in_parent)
        _member(self.parent, self.removed_in_parent, status=M.STATUS_REMOVED)
        self.pending_in_parent = _user("cekajici-v-rodici")
        _member(self.child, self.pending_in_parent)
        _member(self.parent, self.pending_in_parent, status=M.STATUS_PENDING)
        self.removed_in_child = _user("odebrany-v-diteti")
        _member(self.child, self.removed_in_child, status=M.STATUS_REMOVED)
        self.pending_link_member = _user("clen-cekajici")
        _member(self.pending_child, self.pending_link_member)
        self.child_admin = _user("spravce-ditete")
        _member(self.child, self.child_admin, role=M.ROLE_ADMIN)
        self.parent_only = _user("jen-rodic")
        _member(self.parent, self.parent_only)
        self.sibling_only = _user("jen-sourozenec")
        _member(self.sibling, self.sibling_only)
        self.outsider = _user("cizi")

    def api(self, user=None):
        c = APIClient()
        if user is not None:
            c.force_authenticate(user)
        return c


class DerivedMembershipRulesTests(Base):
    def test_members_of_active_descendants_are_derived(self):
        ids = derived_member_ids(self.parent)
        for u in (self.child_member, self.deep, self.two_children, self.child_admin, self.sibling_only):
            self.assertIn(u.pk, ids)

    def test_excluded_cases(self):
        ids = derived_member_ids(self.parent)
        for u in (
            self.direct,               # přímý člen, žádné zdvojení
            self.owner,                # vlastník rodiče
            self.removed_in_parent,    # odebrání v rodiči se respektuje
            self.pending_in_parent,    # čekající žádost se nepřebíjí
            self.removed_in_child,     # neaktivní v podřízené komunitě
            self.pending_link_member,  # neschválená vazba
            self.outsider,
        ):
            self.assertNotIn(u.pk, ids, u.email)

    def test_non_public_parent_gives_no_derived_membership(self):
        for vis in (Workspace.VISIBILITY_PRIVATE, Workspace.VISIBILITY_UNLISTED):
            p = _ws(f"rodic-{vis}", self.owner, visibility=vis)
            c = _ws(f"dite-{vis}", self.child_owner, parent=p)
            u = _user(f"clen-{vis}")
            _member(c, u)
            self.assertEqual(derived_member_ids(p), set())
            self.assertFalse(is_derived_member(u, p))

    def test_leaving_child_ends_derived_membership_unless_other_link(self):
        m = M.objects.get(workspace=self.child, user=self.child_member)
        m.status = M.STATUS_REMOVED
        m.save()
        self.assertFalse(is_derived_member(self.child_member, self.parent))
        # Člen dvou podřízených komunit si vazbu ponechá přes druhou.
        M.objects.filter(workspace=self.child, user=self.two_children).update(status=M.STATUS_REMOVED)
        self.assertTrue(is_derived_member(self.two_children, self.parent))

    def test_direct_membership_is_kept_after_leaving_child(self):
        M.objects.filter(workspace=self.child, user=self.direct).delete()
        self.assertTrue(
            M.objects.filter(workspace=self.parent, user=self.direct, status=M.STATUS_ACTIVE).exists()
        )

    def test_detaching_child_ends_derived_membership(self):
        self.child.parent_community = None
        self.child.parent_link_status = ""
        self.child.save()
        self.assertFalse(is_derived_member(self.child_member, self.parent))
        self.assertFalse(is_derived_member(self.deep, self.parent))

    def test_no_membership_rows_are_created(self):
        before = M.objects.count()
        derived_member_ids(self.parent)
        self.api(self.child_member).get("/api/workspaces/rodic/detail/")
        self.api(self.child_member).get("/api/discussions/workspace/rodic/topics/")
        notify_event_available_in_workspaces(_event(self.parent, "kemp"), [self.parent.pk])
        self.assertEqual(M.objects.count(), before)


class DerivedAccessTests(Base):
    def test_detail_flags_derived_membership_without_role(self):
        r = self.api(self.child_member).get("/api/workspaces/rodic/detail/")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.data["my_role"])
        self.assertTrue(r.data["my_derived_membership"])
        for u in (self.outsider, self.removed_in_parent, self.pending_link_member):
            r = self.api(u).get("/api/workspaces/rodic/detail/")
            self.assertFalse(r.data["my_derived_membership"], u.email)
        r = self.api(self.parent_only).get("/api/workspaces/rodic/detail/")
        self.assertEqual(r.data["my_role"], M.ROLE_MEMBER)
        self.assertFalse(r.data["my_derived_membership"])

    def test_admin_rights_are_not_transferred(self):
        c = self.api(self.child_admin)
        r = c.get("/api/workspaces/rodic/detail/")
        self.assertIsNone(r.data["my_role"])
        self.assertEqual(c.patch("/api/workspaces/rodic/detail/", {"name": "X"}, format="json").status_code, 403)
        self.assertIn(c.get("/api/workspaces/rodic/members/").status_code, (403, 404))
        self.assertIn(c.get("/api/workspaces/rodic/members/?include_children=1").status_code, (403, 404))
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.name, "Rodic")

    def test_private_parent_keeps_approval(self):
        p = _ws("soukroma", self.owner, visibility=Workspace.VISIBILITY_PRIVATE)
        c = _ws("dite-soukrome", self.child_owner, parent=p)
        u = _user("clen-soukromeho")
        _member(c, u)
        self.assertEqual(self.api(u).get("/api/workspaces/soukroma/detail/").status_code, 404)
        self.assertEqual(self.api(u).get("/api/discussions/workspace/soukroma/topics/").status_code, 403)

    def test_wall_access_for_derived_member_without_moderation(self):
        c = self.api(self.child_member)
        self.assertEqual(c.get("/api/discussions/workspace/rodic/topics/").status_code, 200)
        r = c.post("/api/discussions/workspace/rodic/topics/", {"title": "Ahoj", "pinned": True}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertFalse(r.data["pinned"])

    def test_wall_denied_for_excluded(self):
        for u in (self.removed_in_parent, self.pending_in_parent, self.removed_in_child,
                  self.pending_link_member, self.outsider):
            r = self.api(u).get("/api/discussions/workspace/rodic/topics/")
            self.assertEqual(r.status_code, 403, u.email)

    def test_derived_member_does_not_see_drafts(self):
        _event(self.parent, "koncept", status=Event.STATUS_DRAFT)
        _event(self.parent, "verejna")
        r = self.api(self.child_member).get("/api/workspaces/rodic/events/")
        slugs = {e["slug"] for e in r.data}
        self.assertIn("verejna", slugs)
        self.assertNotIn("koncept", slugs)


class DerivedNotificationTests(Base):
    def test_parent_event_notifies_descendant_members_once(self):
        ev = _event(self.parent, "kemp")
        notify_event_available_in_workspaces(ev, [self.parent.pk], actor=self.owner)
        got = _notified(ev)
        for u in (self.child_member, self.deep, self.two_children, self.direct,
                  self.parent_only, self.sibling_only, self.child_admin):
            self.assertEqual(got.count(u.pk), 1, u.email)
        for u in (self.removed_in_parent, self.pending_in_parent, self.removed_in_child,
                  self.pending_link_member, self.outsider, self.owner):
            self.assertNotIn(u.pk, got, u.email)
        # Opakované spuštění nic nezdvojí.
        notify_event_available_in_workspaces(ev, [self.parent.pk], actor=self.owner)
        self.assertEqual(_notified(ev), got)

    def test_opt_out_is_respected(self):
        self.child_member.notify_on_event_update = False
        self.child_member.save()
        ev = _event(self.parent, "kemp")
        notify_event_available_in_workspaces(ev, [self.parent.pk])
        self.assertNotIn(self.child_member.pk, _notified(ev))

    def test_invite_only_event_reaches_only_direct_members(self):
        ev = _event(self.parent, "pozvanky", visibility=Event.VISIBILITY_INVITE_ONLY)
        notify_event_available_in_workspaces(ev, [self.parent.pk])
        got = _notified(ev)
        self.assertIn(self.parent_only.pk, got)
        self.assertNotIn(self.child_member.pk, got)

    def test_private_parent_event_not_sent_to_child_members(self):
        p = _ws("soukroma", self.owner, visibility=Workspace.VISIBILITY_PRIVATE)
        c = _ws("dite-soukrome", self.child_owner, parent=p)
        u = _user("clen-soukromeho")
        _member(c, u)
        ev = _event(p, "tajna")
        notify_event_available_in_workspaces(ev, [p.pk])
        self.assertNotIn(u.pk, _notified(ev))

    def test_local_child_event_is_not_spread(self):
        ev = _event(self.child, "lokalni")
        notify_event_available_in_workspaces(ev, [self.child.pk])
        got = _notified(ev)
        self.assertIn(self.child_member.pk, got)
        self.assertIn(self.deep.pk, got)  # vnouče je pod dítětem
        for u in (self.parent_only, self.sibling_only, self.owner):
            self.assertNotIn(u.pk, got, u.email)

    def test_unpublished_event_sends_nothing(self):
        ev = _event(self.parent, "koncept", status=Event.STATUS_DRAFT)
        self.assertEqual(notify_event_available_in_workspaces(ev, [self.parent.pk]), 0)


class MyWorkspacesDerivedTests(Base):
    URL = "/api/workspaces/mine/"

    def _mine(self, user):
        r = self.api(user).get(self.URL)
        self.assertEqual(r.status_code, 200)
        return r.data

    def _entries(self, user, slug):
        return [w for w in self._mine(user) if w["slug"] == slug]

    def test_parent_listed_once_as_derived_without_role(self):
        for u in (self.child_member, self.two_children, self.child_admin):
            entries = self._entries(u, "rodic")
            self.assertEqual(len(entries), 1, u.email)
            e = entries[0]
            self.assertIsNone(e["my_role"])
            self.assertTrue(e["my_derived_membership"])
            self.assertFalse(e["can_share_events"])
        # Vlastní komunita zůstává se svou rolí.
        own = self._entries(self.child_admin, "dite")
        self.assertEqual(len(own), 1)
        self.assertEqual(own[0]["my_role"], M.ROLE_ADMIN)

    def test_multi_level_lists_all_public_ancestors(self):
        slugs = {w["slug"] for w in self._mine(self.deep) if w.get("my_derived_membership")}
        self.assertEqual(slugs, {"dite", "rodic"})

    def test_direct_member_not_duplicated(self):
        entries = self._entries(self.direct, "rodic")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["my_role"], M.ROLE_MEMBER)
        self.assertFalse(entries[0].get("my_derived_membership", False))

    def test_excluded_users_get_no_derived_entry(self):
        for u in (self.removed_in_parent, self.pending_in_parent, self.removed_in_child,
                  self.pending_link_member, self.outsider):
            derived = [w for w in self._entries(u, "rodic") if w.get("my_derived_membership")]
            self.assertEqual(derived, [], u.email)

    def test_disappears_after_leaving_unless_other_link(self):
        M.objects.filter(workspace=self.child, user=self.child_member).update(status=M.STATUS_REMOVED)
        self.assertEqual(self._entries(self.child_member, "rodic"), [])
        M.objects.filter(workspace=self.child, user=self.two_children).update(status=M.STATUS_REMOVED)
        self.assertEqual(len(self._entries(self.two_children, "rodic")), 1)

    def test_disappears_after_detaching_child(self):
        self.child.parent_community = None
        self.child.parent_link_status = ""
        self.child.save()
        self.assertEqual(self._entries(self.child_member, "rodic"), [])

    def test_no_membership_rows_are_created(self):
        before = M.objects.count()
        self._mine(self.deep)
        self.assertEqual(M.objects.count(), before)


class NonPublicIntermediateTests(TestCase):
    """verejna ── (soukroma | neverejna) ── list: mezilehlá neveřejná
    komunita se odvozeným členstvím nezpřístupní."""

    def test_intermediate_non_public_stays_closed(self):
        owner = _user("vlastnik")
        for vis in (Workspace.VISIBILITY_PRIVATE, Workspace.VISIBILITY_UNLISTED):
            top = _ws(f"verejna-{vis}", owner)
            mid = _ws(f"stredni-{vis}", owner, parent=top, visibility=vis)
            leaf = _ws(f"list-{vis}", owner, parent=mid)
            u = _user(f"clen-listu-{vis}")
            _member(leaf, u)
            c = APIClient()
            c.force_authenticate(u)

            self.assertTrue(is_derived_member(u, top))
            self.assertFalse(is_derived_member(u, mid))
            self.assertNotIn(u.pk, derived_member_ids(mid))
            slugs = {w["slug"] for w in c.get("/api/workspaces/mine/").data}
            self.assertIn(top.slug, slugs)
            self.assertNotIn(mid.slug, slugs)
            r = c.get(f"/api/workspaces/{mid.slug}/detail/")
            if vis == Workspace.VISIBILITY_PRIVATE:
                self.assertEqual(r.status_code, 404)
            else:
                self.assertIsNone(r.data["my_role"])
                self.assertFalse(r.data["my_derived_membership"])
            self.assertEqual(
                c.get(f"/api/discussions/workspace/{mid.slug}/topics/").status_code, 403
            )
            ev = _event(mid, f"akce-{vis}")
            notify_event_available_in_workspaces(ev, [mid.pk])
            self.assertNotIn(u.pk, _notified(ev))
