from django.apps import AppConfig


class OlafMcpConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "olaf_mcp"
    verbose_name = "OLAF MCP"

    def ready(self) -> None:
        from django.contrib import admin
        from oauth2_provider import models as oauth_models

        # Registrace nástrojů, rolí a skillů domén nasazení (MCP_DOMAINS)
        # do společných registrů.
        from . import domains, skills  # noqa: F401

        for domain in domains.configured():
            domains.load_modules(domain)
        # Celý registr nástrojů i rolí musí odpovídat doménám nasazení; poté se uzamkne a
        # další registrace (např. pozdním importem modulu) selže.
        from . import roles, tools

        domains.verify_registry()
        tools.seal()
        roles.seal()

        # Produkční konfigurace MCP za proxy; vývoj a vypnutý server beze změny.
        from django.conf import settings

        from . import deploy_checks

        deploy_checks.verify(settings)

        # Modely django-oauth-toolkit v Django adminu zatím nevystavujeme:
        # správa klientů a tokenů přijde v pozdější etapě a nesmí být
        # dostupná mimo vypínač MCP_ENABLED. ready() běží až po
        # admin.autodiscover(), proto se odregistrovává tady.
        for model in (
            oauth_models.get_application_model(),
            oauth_models.get_access_token_model(),
            oauth_models.get_grant_model(),
            oauth_models.get_id_token_model(),
            oauth_models.get_refresh_token_model(),
        ):
            if admin.site.is_registered(model):
                admin.site.unregister(model)
