import { apiOrigin } from "./api";

export type SafeNext =
  | { kind: "relative"; href: string }
  | { kind: "absolute"; href: string };

// Zpětné lomítko a řídicí znaky v cíli nepřijímáme.
const FORBIDDEN_CHARS = /[\\\u0000-\u001f\u007f-\u009f]/;

// Zástupný origin jen pro vyhodnocení relativní cesty.
const RELATIVE_BASE = "http://olaf.invalid";

/**
 * Vyhodnotí parametr `?next=`. Vrací relativní cestu v aplikaci, nebo
 * absolutní URL stránky souhlasu na API; jinak null.
 */
export function safeNext(next: string | null): SafeNext | null {
  if (!next || FORBIDDEN_CHARS.test(next)) return null;

  try {
    if (next.startsWith("/")) {
      if (next.startsWith("//")) return null;
      // Cíl normalizujeme proti zástupnému originu (tečkové segmenty).
      const u = new URL(next, RELATIVE_BASE);
      if (u.origin !== RELATIVE_BASE || u.pathname.startsWith("//")) return null;
      return { kind: "relative", href: u.pathname + u.search + u.hash };
    }

    const url = new URL(next);
    const allowed =
      (url.protocol === "http:" || url.protocol === "https:") &&
      url.origin === apiOrigin() &&
      url.pathname === "/oauth/authorize/" &&
      !url.username &&
      !url.password &&
      // url.hash je prázdný i pro samotné "#", proto kontrola vstupu.
      !next.includes("#");
    return allowed ? { kind: "absolute", href: url.href } : null;
  } catch {
    return null;
  }
}
