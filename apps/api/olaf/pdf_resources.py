"""Resource loading for WeasyPrint PDF rendering.

PDFs are rendered from HTML that can contain user-supplied content, so the
renderer may not load anything from the network or the local filesystem.
Only resources embedded in the document as ``data:`` URIs are allowed.
"""
from __future__ import annotations

from urllib.parse import urlsplit


class BlockedPdfResource(ValueError):
    """Raised for every resource that is not an embedded ``data:`` URI."""


def data_uri_only_url_fetcher(url: str, *args, **kwargs) -> dict:
    """WeasyPrint ``url_fetcher`` that serves only ``data:`` URIs."""
    scheme = urlsplit(url).scheme.lower()
    if not scheme == "data":
        raise BlockedPdfResource(f"PDF resource blocked (scheme: {scheme or 'none'})")
    from weasyprint.urls import default_url_fetcher  # local import — heavy

    return default_url_fetcher(url, *args, **kwargs)
