"""Správa skillů v Django adminu (A8, T8).

Přístup mají jen uživatelé s ``is_staff`` a výslovně přidělenými
oprávněními modelů; publikovat a vracet verze smí jen držitel oprávnění
``olaf_mcp.publish_skillversion`` (tvůrci aplikace). Role v aplikaci
(organizátor, správce komunity...) žádné z těchto oprávnění nedávají.
"""
from __future__ import annotations

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.template.response import TemplateResponse

from . import domains, skills
from .models import Skill, SkillChange, SkillVersion
from .roles import role_choices

PUBLISH_PERMISSION = "olaf_mcp.publish_skillversion"


def _can_publish(request) -> bool:
    return settings.MCP_ENABLED and request.user.has_perm(PUBLISH_PERMISSION)


class McpEnabledAdmin(admin.ModelAdmin):
    """Při vypnutém MCP (MCP_ENABLED=False) není správa skillů v adminu
    dostupná nikomu, ani superuživateli: modul se nezobrazí a všechny
    stránky i akce vrací 403. Vyhodnocuje se při každém požadavku."""

    def has_module_permission(self, request) -> bool:
        return settings.MCP_ENABLED and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None) -> bool:
        return settings.MCP_ENABLED and super().has_view_permission(request, obj)

    def has_add_permission(self, request, *args) -> bool:
        return settings.MCP_ENABLED and super().has_add_permission(request, *args)

    def has_change_permission(self, request, obj=None) -> bool:
        return settings.MCP_ENABLED and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        return settings.MCP_ENABLED and super().has_delete_permission(request, obj)


class SkillVersionInline(admin.TabularInline):
    model = SkillVersion
    fields = ("number", "status", "title", "published_at")
    readonly_fields = fields
    extra = 0
    can_delete = False
    show_change_link = True
    ordering = ("-number",)

    def has_add_permission(self, request, obj=None) -> bool:
        return False


@admin.register(Skill)
class SkillAdmin(McpEnabledAdmin):
    list_display = ("code", "domain", "is_active", "current_version", "updated_at")
    list_filter = ("is_active", "domain")
    search_fields = ("code",)
    inlines = [SkillVersionInline]

    @admin.display(description="aktuální verze")
    def current_version(self, obj: Skill):
        return obj.published_version.number if obj.published_version_id else "-"

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("code", "domain", "is_active")
        return ("code", "domain", "is_active", "published_version")

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        readonly = ["code", "domain", "published_version"]
        if not _can_publish(request):
            # Zapnutí/vypnutí mění, co uživatelé dostanou: jen tvůrci s publikací.
            readonly.append("is_active")
        return readonly

    def has_delete_permission(self, request, obj=None) -> bool:
        # Skill se nemaže (audit a historie verzí); vypíná se.
        return False

    def save_model(self, request, obj: Skill, form, change) -> None:
        super().save_model(request, obj, form, change)
        if not change:
            skills.log_change(SkillChange.Action.SKILL_CREATED, obj.code, actor=request.user)
        elif "is_active" in form.changed_data:
            action = (
                SkillChange.Action.SKILL_ACTIVATED if obj.is_active
                else SkillChange.Action.SKILL_DEACTIVATED
            )
            skills.log_change(action, obj.code, actor=request.user)


class SkillVersionForm(forms.ModelForm):
    roles = forms.MultipleChoiceField(
        label="Role",
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="Komu je skill dostupný. Bez rolí je dostupný jen při volbě „pro všechny přihlášené“.",
    )

    class Meta:
        model = SkillVersion
        fields = ("skill", "title", "description", "content", "roles", "for_all_users")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # U existujícího skillu jen role jeho domény; při zakládání se
        # role ověří proti doméně vybraného skillu ve validaci modelu.
        skill = self.instance.skill if self.instance.skill_id else None
        domain = domains.skill_domain(skill.domain) if skill is not None else None
        self.fields["roles"].choices = role_choices(domain) if skill is not None and domain else (
            [] if skill is not None else role_choices()
        )
        if "skill" in self.fields:
            self.fields["skill"].queryset = Skill.objects.order_by("code")

    def clean_roles(self):
        return sorted(self.cleaned_data.get("roles") or [])

    def _post_clean(self):
        # Číslo verze přidělí ``save_model``; dočasné, aby prošla validace modelu.
        if self.instance.number is None:
            self.instance.number = 0
        super()._post_clean()


@admin.register(SkillVersion)
class SkillVersionAdmin(McpEnabledAdmin):
    form = SkillVersionForm
    list_display = (
        "skill", "number", "status", "is_current", "title", "published_at", "published_by",
    )
    list_filter = ("status", "skill")
    search_fields = ("skill__code", "title")
    readonly_fields = ("number", "status", "created_by", "published_at", "published_by")
    actions = ["publish_selected", "rollback_to_selected", "new_draft_from_selected"]

    @admin.display(description="aktuální", boolean=True)
    def is_current(self, obj: SkillVersion) -> bool:
        return obj.skill.published_version_id == obj.pk

    def get_readonly_fields(self, request, obj=None):
        fields = list(self.readonly_fields)
        if obj is not None:
            fields.append("skill")
        return fields

    def has_change_permission(self, request, obj=None) -> bool:
        if obj is not None and obj.is_published:
            return False  # publikovaná verze je neměnná (jen náhled)
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        if obj is not None and obj.is_published:
            return False
        return super().has_delete_permission(request, obj)

    def has_publish_permission(self, request) -> bool:
        return _can_publish(request)

    def save_model(self, request, obj: SkillVersion, form, change) -> None:
        if change:
            super().save_model(request, obj, form, change)
            skills.log_change(
                SkillChange.Action.VERSION_UPDATED, obj.skill.code, actor=request.user,
                version=obj.number, detail=",".join(form.changed_data),
            )
            return
        with transaction.atomic():
            Skill.objects.select_for_update().get(pk=obj.skill_id)
            obj.number = skills.next_version_number(obj.skill)
            obj.created_by = request.user
            super().save_model(request, obj, form, change)
        skills.log_change(
            SkillChange.Action.VERSION_CREATED, obj.skill.code, actor=request.user,
            version=obj.number,
        )

    def delete_model(self, request, obj: SkillVersion) -> None:
        code, number = obj.skill.code, obj.number
        super().delete_model(request, obj)
        skills.log_change(
            SkillChange.Action.VERSION_DELETED, code, actor=request.user, version=number
        )

    def delete_queryset(self, request, queryset) -> None:
        if any(obj.is_published for obj in queryset):
            self.message_user(request, "Publikovanou verzi skillu nelze smazat.", messages.ERROR)
            return
        for obj in queryset:
            self.delete_model(request, obj)

    def _run(self, request, queryset, operation, done: str) -> None:
        for version in queryset.select_related("skill"):
            try:
                operation(version, request.user)
            except (skills.SkillError, ValidationError) as exc:
                text = exc.messages if isinstance(exc, ValidationError) else [str(exc)]
                self.message_user(request, f"{version}: {' '.join(text)}", messages.ERROR)
            else:
                self.message_user(request, f"{version}: {done}", messages.SUCCESS)

    @admin.action(description="Schválit a publikovat vybraný koncept", permissions=["publish"])
    def publish_selected(self, request, queryset):
        """Dvoukrokově: náhled konceptu a potvrzení otisku zkontrolovaného obsahu."""
        if queryset.count() != 1:
            self.message_user(request, "Vyberte právě jeden koncept.", messages.ERROR)
            return None
        version = queryset.select_related("skill").get()
        if request.POST.get("confirm") == "yes":
            fingerprint = request.POST.get("fingerprint", "")

            def approve(item, actor):
                skills.publish(item, actor, approved_fingerprint=fingerprint)

            self._run(request, queryset, approve, "schváleno a publikováno")
            return None
        if not version.is_published:
            labels = dict(role_choices())
            context = {
                **self.admin_site.each_context(request),
                "title": f"Schválit a publikovat {version}",
                "version": version,
                "fingerprint": version.fingerprint(),
                "role_labels": [labels.get(code, code) for code in version.roles],
                "opts": self.model._meta,
                "action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
            }
            return TemplateResponse(request, "admin/olaf_mcp/publish_confirm.html", context)
        self._run(request, queryset, skills.publish, "")
        return None

    @admin.action(
        description="Vrátit skill na vybranou dříve publikovanou verzi", permissions=["publish"]
    )
    def rollback_to_selected(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Vyberte právě jednu verzi.", messages.ERROR)
            return
        self._run(request, queryset, skills.rollback, "je znovu aktuální verzí")

    @admin.action(description="Vytvořit nový koncept z vybrané verze", permissions=["add"])
    def new_draft_from_selected(self, request, queryset):
        def copy(version, actor):
            skills.create_draft(version.skill, actor, source=version)

        self._run(request, queryset, copy, "vytvořen nový koncept")


@admin.register(SkillChange)
class SkillChangeAdmin(McpEnabledAdmin):
    list_display = (
        "created_at", "action", "skill_code", "version_number", "previous_version_number", "actor",
    )
    list_filter = ("action",)
    search_fields = ("skill_code",)

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False
