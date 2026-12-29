from rest_framework.authentication import CSRFCheck
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission


class CsrfForAnonymous(BasePermission):
    """Vynutí CSRF token i u nepřihlášených požadavků.

    DRF kontroluje CSRF jen u přihlášené session. Endpointy registrace,
    ověření, dokončení účtu, přihlášení a obnovy hesla jsou ale anonymní
    a některé z nich zakládají session, takže token vyžadujeme vždy.
    Frontend ho posílá v hlavičce X-CSRFToken u všech zápisů.
    """

    def has_permission(self, request, view) -> bool:
        check = CSRFCheck(lambda _request: None)
        check.process_request(request._request)
        reason = check.process_view(request._request, None, (), {})
        if reason:
            raise PermissionDenied(f"CSRF Failed: {reason}")
        return True
