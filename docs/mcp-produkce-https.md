# MCP a OAuth v produkci za proxy (HTTPS, HSTS, Origin, proxy)

Společné pro OLAF Events a OLAF Training (aplikace `olaf_mcp`, nastavení `olaf.settings_prod`).
Dokument popisuje nutné nastavení. Samotný dokument nic neaktivuje: proměnné se nastavují
v prostředí nasazení (Azure Container Apps) až po samostatném schválení.

## Co platí už dnes (`settings_prod.py`)
- TLS ukončuje Container Apps. Aplikace pozná HTTPS podle `X-Forwarded-Proto`
  (`SECURE_PROXY_SSL_HEADER`) a přesměruje HTTP na HTTPS (`DJANGO_SECURE_SSL_REDIRECT`, výchozí zapnuto).
- Cookies `Secure`, HSTS s `includeSubDomains`, bez preload.
- Lokální vývoj (`olaf.settings`) nic z toho nepoužívá. Hlavička `X-Forwarded-Proto` se tam ignoruje.

## Proměnné prostředí
| Proměnná | Výchozí | Produkce |
|---|---|---|
| `API_PUBLIC_URL` | `http://localhost:8000` | **Povinně** veřejná adresa API, `https://host[:port]`, bez cesty. Je z ní vydavatel OAuth, všechny adresy OAuth v metadatech, adresa MCP zdroje (`/mcp`), na kterou se vážou tokeny, a odkazy na potvrzení. Adresy OAuth se nikdy neberou z hlaviček požadavku. |
| `MCP_ALLOWED_ORIGINS` | prázdné | Povolené hodnoty hlavičky `Origin` na `/mcp` (ochrana proti DNS rebinding). Prázdné = požadavek s `Origin` se odmítne (MCP klienti na serveru ho neposílají). Jen přesné hodnoty `https://host[:port]`, malými písmeny, bez lomítka na konci. |
| `MCP_TRUSTED_PROXY_HOPS` | `0` | Počet důvěryhodných proxy, které doplňují `X-Forwarded-For`. Použije se adresa doplněná nejvzdálenější důvěryhodnou proxy, hodnoty dopsané klientem vlevo se ignorují. `0` = `REMOTE_ADDR`. Za Container Apps je nutné hodnotu ověřit na skutečném nasazení (pravděpodobně `1`, NEOVĚŘENO). Při `0` za proxy sdílejí všichni klienti limity MCP a OAuth podle adresy proxy (varování `olaf_mcp.W001`). Rozsah 0–5. |
| `DJANGO_SECURE_HSTS_SECONDS` | `2592000` (30 dní) | Doba HSTS. Prodlužovat až po ověření HTTPS na všech subdoménách (`includeSubDomains`). `0` = HSTS vypnuto. Záporná hodnota zastaví start. |

## Kontrola při startu
Při `MCP_ENABLED=true` a vypnutém `DEBUG` se aplikace nespustí, pokud:
- `API_PUBLIC_URL` není `https://host[:port]` bez cesty, dotazu a přihlašovacích údajů;
- `MCP_ALLOWED_ORIGINS` obsahuje hodnotu, která není přesný origin `https://…`;
- `MCP_TRUSTED_PROXY_HOPS` je mimo rozsah 0–5.

Se zapnutým MCP spouštějte před nasazením `python manage.py check`. Při vypnutém MCP se nic nemění.

## Před zapnutím v produkci (k samostatnému schválení)
1. Nastavit `API_PUBLIC_URL` na veřejnou HTTPS adresu API. Šablona infrastruktury ji dnes nenastavuje (NEOVĚŘENO, zda je nastavena ručně).
2. Ověřit tvar `X-Forwarded-For` a `X-Forwarded-Proto` za ingress Container Apps a podle toho nastavit `MCP_TRUSTED_PROXY_HOPS`.
3. Ověřit, že aplikace je dostupná jen přes ingress. Hlavičky proxy jsou důvěryhodné jen tehdy, když je proxy přepisuje.
4. `MCP_ALLOWED_ORIGINS` nechat prázdné, pokud žádný konkrétní webový klient nevyžaduje `Origin`.
