from django import template

from olaf_mcp import domains

register = template.Library()


@register.simple_tag
def mcp_app_title() -> str:
    """Název aplikace na stránkách MCP a OAuth (hlavní doména nasazení)."""
    return domains.primary().title
