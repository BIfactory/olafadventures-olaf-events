"""Stránkování pro MCP: neprůhledný podepsaný kurzor.

Kurzor je vázaný na nástroj (nebo metodu) a uživatele a má omezenou
platnost, takže ho nelze podvrhnout ani přenést na jiný účet.
"""
from __future__ import annotations

from django.core import signing

CURSOR_SALT = "olaf_mcp.cursor"
CURSOR_MAX_AGE = 60 * 60
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50
MAX_CURSOR_LENGTH = 512
# Hluboké stránkování přes OFFSET je drahé; domény s velkými daty použijí
# vlastní (keyset) kurzor.
MAX_OFFSET = 10_000

CURSOR_SCHEMA = {
    "type": "string",
    "maxLength": MAX_CURSOR_LENGTH,
    "description": "Kurzor další stránky z pole nextCursor předchozí odpovědi.",
}
LIMIT_SCHEMA = {
    "type": "integer",
    "minimum": 1,
    "maximum": MAX_PAGE_SIZE,
    "description": f"Počet položek na stránku (výchozí {DEFAULT_PAGE_SIZE}).",
}


class InvalidCursor(ValueError):
    pass


def encode_cursor(scope_key: str, user_id, offset: int) -> str:
    return signing.dumps({"k": scope_key, "u": user_id, "o": offset}, salt=CURSOR_SALT)


def decode_cursor(cursor: str | None, scope_key: str, user_id) -> int:
    if cursor is None:
        return 0
    if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR_LENGTH:
        raise InvalidCursor
    try:
        data = signing.loads(cursor, salt=CURSOR_SALT, max_age=CURSOR_MAX_AGE)
    except signing.BadSignature as exc:
        raise InvalidCursor from exc
    if not isinstance(data, dict) or data.get("k") != scope_key or data.get("u") != user_id:
        raise InvalidCursor
    offset = data.get("o")
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= MAX_OFFSET:
        raise InvalidCursor
    return offset


def paginate(items, *, scope_key: str, user_id, cursor: str | None, limit: int | None):
    """Vrátí (stránka, next_cursor). ``items`` může být seznam i QuerySet.

    QuerySet musí mít stabilní řazení (order_by s jedinečným klíčem).
    """
    size = min(max(1, limit or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)
    offset = decode_cursor(cursor, scope_key, user_id)
    page = list(items[offset : offset + size + 1])
    next_cursor = None
    if len(page) > size:
        page = page[:size]
        if offset + size <= MAX_OFFSET:
            next_cursor = encode_cursor(scope_key, user_id, offset + size)
    return page, next_cursor
