"""Storage for private participant files.

Uses the "private" entry of STORAGES. In production this is a dedicated Azure
Blob container that hands out short-lived, read-only links.
"""
from django.conf import settings
from django.core.checks import Error, register
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import storages
from storages.backends.azure_storage import AzureStorage

PRIVATE_AZURE_BACKEND = "olaf.private_storage.PrivateAzureStorage"
# Upper bound for the lifetime of a private link, in seconds.
MAX_EXPIRATION_SECS = 600


class PrivateAzureStorage(AzureStorage):
    """AzureStorage whose URLs are always signed, read-only and time-limited."""

    def __init__(self, **settings):
        super().__init__(**settings)
        if (
            isinstance(self.expiration_secs, bool)
            or not isinstance(self.expiration_secs, int)
            or not 0 < self.expiration_secs <= MAX_EXPIRATION_SECS
        ):
            raise ImproperlyConfigured(
                "Private storage requires expiration_secs to be an integer "
                f"between 1 and {MAX_EXPIRATION_SECS}."
            )
        if self.overwrite_files is not False:
            raise ImproperlyConfigured(
                "Private storage requires overwrite_files to be False."
            )
        if not self.azure_container:
            raise ImproperlyConfigured("Private storage requires azure_container.")

    def url(self, name, expire=None, parameters=None, mode="r"):
        """Return a read-only link; `mode` is accepted but always "r"."""
        if parameters:
            raise ValueError("Extra link parameters are not supported.")
        if expire is None:
            expire = self.expiration_secs
        if not 0 < expire <= self.expiration_secs:
            raise ValueError(
                f"expire must be between 1 and {self.expiration_secs} seconds."
            )
        return super().url(name, expire=expire, mode="r")


def private_storage():
    """Return the "private" storage; used as the `storage` of model file fields.

    Migrations import this function by its path, so it must stay here
    permanently under this name.
    """
    return storages["private"]


@register("olaf_storage")
def check_private_storage(app_configs=None, **kwargs):
    """Require Azure-backed private storage where settings ask for it.

    Runs with `check` and `migrate` (the container entrypoint), not with
    `collectstatic`, which runs at image build time without credentials.
    """
    if not getattr(settings, "PRIVATE_STORAGE_REQUIRE_AZURE", False):
        return []
    backend = settings.STORAGES.get("private", {}).get("BACKEND")
    if backend != PRIVATE_AZURE_BACKEND:
        return [
            Error(
                "Private file storage is not configured for Azure Blob Storage.",
                hint=(
                    "Set AZURE_STORAGE_CONNECTION_STRING and "
                    "AZURE_STORAGE_CONTAINER_PRIVATE."
                ),
                id="olaf.E001",
            )
        ]
    return []
