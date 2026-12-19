"""Požadavky, které účastník musí ke své registraci splnit.

Jedno místo pro výpočet stavu dokumentů a smlouvy jedné registrace
(RSVP). Používá ho dashboard „Čeká na tebe" (`accounts.views.me_todo`)
a stejnou logiku má využít i přehled „Moje registrace", aby obě místa
ukazovala totéž.

Nic neukládá, jen čte existující data:
- dokumenty: `Event.required_documents` + `RSVPDocument` (platí
  poslední nahraný soubor pro daný klíč),
- smlouva: `contracts.EventContract` + `contracts.RSVPContract`.
"""
from __future__ import annotations

DOC_MISSING = "missing"
DOC_PENDING = "pending"
DOC_VERIFIED = "verified"
DOC_REJECTED = "rejected"

# Stavy dokumentu, se kterými musí účastník ještě něco udělat.
DOC_ACTION_STATES = (DOC_MISSING, DOC_REJECTED)

CONTRACT_NOT_SENT = "not_sent"


def _required_specs(event) -> list[dict]:
    """Povinné položky `required_documents`. Výchozí `required=True`
    odpovídá validaci v `EventSerializer.validate_required_documents`."""
    specs = []
    for spec in event.required_documents or []:
        if not isinstance(spec, dict):
            continue
        key = spec.get("key")
        if not key or not spec.get("required", True):
            continue
        specs.append(spec)
    return specs


def document_state(doc) -> str:
    """Stav jednoho nahraného souboru (None = nic nenahráno)."""
    if doc is None:
        return DOC_MISSING
    if doc.rejected_at is not None:
        return DOC_REJECTED
    if doc.verified_at is not None:
        return DOC_VERIFIED
    return DOC_PENDING


def required_document_states(rsvp) -> list[dict]:
    """Stav každého povinného dokumentu registrace.

    Rozhoduje poslední nahraný soubor pro klíč: nový upload po zamítnutí
    tak zamítnutí nahradí a dokument čeká na kontrolu organizátorem.
    """
    from .models import RSVPDocument

    specs = _required_specs(rsvp.event)
    if not specs:
        return []

    latest: dict[str, RSVPDocument] = {}
    for doc in RSVPDocument.objects.filter(rsvp=rsvp).order_by(
        "-uploaded_at", "-id"
    ):
        latest.setdefault(doc.key, doc)

    out = []
    for spec in specs:
        key = spec["key"]
        doc = latest.get(key)
        state = document_state(doc)
        out.append({
            "key": key,
            "label": spec.get("label") or key,
            "state": state,
            "reject_reason": (
                doc.reject_reason if state == DOC_REJECTED else ""
            ),
        })
    return out


def contract_state(rsvp) -> dict | None:
    """Stav smlouvy registrace, nebo None, když akce smlouvu nemá.

    `status`: `not_sent` (smlouva zatím nevznikla) nebo stav
    `RSVPContract` (pending / sent / signed / rejected / expired).
    `signing_url` se vrací jen ve stavu `sent` a jen jako https odkaz —
    jinak účastník podepsat nemůže.
    """
    from contracts.models import EventContract, RSVPContract

    try:
        event_contract = rsvp.event.contract
    except EventContract.DoesNotExist:
        return None

    rc = (
        RSVPContract.objects.filter(rsvp=rsvp, event_contract=event_contract)
        .order_by("-created_at", "-id")
        .first()
    )
    status = rc.status if rc else CONTRACT_NOT_SENT
    signing_url = ""
    if (
        rc is not None
        and status == RSVPContract.STATUS_SENT
        and (rc.signing_url or "").startswith("https://")
    ):
        signing_url = rc.signing_url
    return {
        "status": status,
        "signing_url": signing_url,
        "signed_at": rc.signed_at if rc else None,
    }


def contract_needs_action(state: dict | None) -> bool:
    """Smlouva, kvůli které musí účastník jednat: podepsat (sent), nebo
    požádat organizátora o nové zaslání (rejected / expired). Stavy
    `not_sent` a `pending` čekají na organizátora."""
    from contracts.models import RSVPContract

    if state is None:
        return False
    return state["status"] in (
        RSVPContract.STATUS_SENT,
        RSVPContract.STATUS_REJECTED,
        RSVPContract.STATUS_EXPIRED,
    )


def payment_needs_action(rsvp) -> bool:
    """Platba čeká na účastníka — stejná podmínka jako v dashboardu."""
    from .models import RSVP

    return bool(
        rsvp.payment_status == RSVP.PAYMENT_PENDING and rsvp.payment_due_amount
    )


def payment_state(rsvp) -> dict | None:
    """Stav platby registrace, nebo None, když se platba neřeší
    (akce zdarma a nic není k úhradě)."""
    from .models import RSVP

    if not rsvp.payment_due_amount and rsvp.payment_status in (
        RSVP.PAYMENT_PENDING,
        RSVP.PAYMENT_WAIVED,
    ):
        return None
    return {
        "status": rsvp.payment_status,
        "amount": str(rsvp.payment_due_amount) if rsvp.payment_due_amount else "",
        "currency": rsvp.payment_currency or "CZK",
        "needs_action": payment_needs_action(rsvp),
    }


def is_self_managed(rsvp, admin_workspace_ids=None) -> bool:
    """Organizátor akce nebo správce její komunity požadavky sám sobě
    neplní (stejné pravidlo jako dashboard). Nejde o kontrolu
    oprávnění — jen o to, zda položky zobrazit jako úkoly."""
    if rsvp.is_organizer:
        return True
    if admin_workspace_ids is None:
        from workspaces.models import WorkspaceMember

        return WorkspaceMember.objects.filter(
            workspace_id=rsvp.event.workspace_id,
            user_id=rsvp.user_id,
            role__in=[WorkspaceMember.ROLE_OWNER, WorkspaceMember.ROLE_ADMIN],
        ).exists()
    return rsvp.event.workspace_id in admin_workspace_ids


def rsvp_requirements(rsvp) -> dict:
    """Souhrn požadavků jedné registrace pro přehled „Moje registrace".

    `applies=False` u zrušené / odmítnuté registrace a u organizátora či
    správce akce — dashboard pro ně úkoly také neukazuje. `open_count`
    počítá stejné položky jako dashboard (platba, smlouva, chybějící
    nebo zamítnuté dokumenty).
    """
    from .models import RSVP

    documents = required_document_states(rsvp)
    contract = contract_state(rsvp)
    payment = payment_state(rsvp)
    applies = rsvp.status not in (
        RSVP.STATUS_CANCELLED,
        RSVP.STATUS_NO,
    ) and not is_self_managed(rsvp)
    open_count = 0
    if applies:
        open_count = (
            int(payment_needs_action(rsvp))
            + int(contract_needs_action(contract))
            + sum(1 for d in documents if d["state"] in DOC_ACTION_STATES)
        )
    return {
        "applies": applies,
        "open_count": open_count,
        "documents": documents,
        "contract": contract,
        "payment": payment,
    }
