"""Doména OLAF Events pro společné MCP jádro (viz ``olaf_mcp.domains``)."""
from olaf_mcp.domains import McpDomain

DOMAIN_CODE = "events"
READ_SCOPE = "events:read"
WRITE_SCOPE = "events:write"

DOMAIN = McpDomain(
    code=DOMAIN_CODE,
    title="OLAF Events",
    server_name="olaf-events",
    read_scope=READ_SCOPE,
    write_scope=WRITE_SCOPE,
    scope_labels={
        READ_SCOPE: "Číst data v OLAF Events",
        WRITE_SCOPE: "Zakládat a měnit data v OLAF Events",
    },
    modules=("events_roles", "events_tools", "events_write_tools", "guide"),
    # Skilly AI horského průvodce se doručují vždy s upozorněním (C5).
    skill_content="guide:skill_content",
)
