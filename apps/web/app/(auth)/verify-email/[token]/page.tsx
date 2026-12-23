"use client";

import Link from "next/link";
import { FormEvent, use, useRef, useState } from "react";

import { AuthShell } from "@/components/ui/auth-shell";
import { Button, LinkButton } from "@/components/ui/button";
import { Field, Input } from "@/components/ui/field";
import { ApiError, auth } from "@/lib/api";

type Status = "ready" | "pending" | "success" | "already" | "error";

// Odkaz z e-mailu se ověřuje až kliknutím na tlačítko, ne při načtení
// stránky. Poštovní skenery a náhledy odkazy otevírají dopředu; kdyby
// stránka token odeslala sama, spotřebovaly by ho a uživatel by pak
// viděl chybu, přestože je účet ověřený.
export default function VerifyEmailPage({
  params,
}: {
  params: Promise<{ token: string }>;
}) {
  const { token } = use(params);
  const [status, setStatus] = useState<Status>("ready");
  const [message, setMessage] = useState<string>(
    "Klikni na tlačítko a potvrď, že e-mail patří tobě.",
  );
  const [errorCode, setErrorCode] = useState<string | null>(null);
  const inFlight = useRef(false);

  const [email, setEmail] = useState("");
  const [resending, setResending] = useState(false);
  const [resentNotice, setResentNotice] = useState<string | null>(null);

  async function handleConfirm() {
    if (inFlight.current) return;
    inFlight.current = true;
    setStatus("pending");
    setMessage("Chviličku — ověřujeme tvůj e-mail.");
    try {
      const resp = await auth.verifyEmail(token);
      if ("code" in resp && resp.code === "already_verified") {
        setStatus("already");
        setMessage("Ověření proběhlo dřív. Stačí se přihlásit svým heslem.");
        return;
      }
      setStatus("success");
      // Post-signup redirect: pokud signup shodil `?next=` do
      // localStorage (např. z /[slug]/join přes „Zaregistrovat se"
      // tlačítko), pošleme tam. Fallback na dashboard, když next
      // není přítomný (běžný signup) nebo je nevalidní.
      let nextPath = "/dashboard";
      try {
        const stored = localStorage.getItem("post_signup_next");
        if (stored && stored.startsWith("/") && !stored.startsWith("//")) {
          nextPath = stored;
        }
        localStorage.removeItem("post_signup_next");
      } catch {
        /* localStorage nedostupné — fallback drží */
      }
      setMessage(
        nextPath === "/dashboard"
          ? "Hotovo, přesouváme tě do aplikace…"
          : "Hotovo, pokračujeme…",
      );
      // Auto-login: backend nastavuje session přímo na verify (viz
      // accounts.views.verify_email 2026-09-11). Redirect přes plné
      // navigation (assign) — SPA push by nepřevzalo novou session
      // cookie do fetch layeru.
      setTimeout(() => window.location.assign(nextPath), 400);
    } catch (err) {
      setStatus("error");
      setErrorCode(
        err instanceof ApiError && typeof err.data?.code === "string"
          ? err.data.code
          : null,
      );
      setMessage(
        err instanceof ApiError
          ? err.message
          : "Ověření se nepovedlo. Zkus to prosím znovu.",
      );
      inFlight.current = false;
    }
  }

  async function handleResend(e: FormEvent) {
    e.preventDefault();
    if (!email.trim()) return;
    setResending(true);
    setResentNotice(null);
    try {
      const resp = await auth.resendVerification(email.trim());
      setResentNotice(resp.detail);
    } catch (err) {
      setResentNotice(
        err instanceof ApiError
          ? err.message
          : "Odeslání se nepovedlo. Zkus to prosím za chvíli.",
      );
    } finally {
      setResending(false);
    }
  }

  const title =
    status === "ready"
      ? "Potvrď svůj e-mail"
      : status === "pending"
        ? "Ověřuji e-mail…"
        : status === "success"
          ? "Vítej!"
          : status === "already"
            ? "E-mail je už ověřený"
            : "Ověření se nepovedlo";

  return (
    <AuthShell
      title={title}
      subtitle={message}
      footer={
        status === "error" ? (
          <Link href="/login" className="font-medium text-ink-900 underline">
            Přejít na přihlášení
          </Link>
        ) : null
      }
    >
      {(status === "ready" || status === "pending") && (
        <Button
          type="button"
          variant="primary"
          size="lg"
          fullWidth
          onClick={handleConfirm}
          loading={status === "pending"}
          disabled={status === "pending"}
        >
          {status === "pending" ? "Ověřuji…" : "Potvrdit e-mail"}
        </Button>
      )}

      {status === "success" && (
        <div className="flex justify-center py-2">
          <span className="inline-flex h-8 w-8 animate-spin rounded-full border-2 border-border-strong border-t-brand" />
        </div>
      )}

      {status === "already" && (
        <LinkButton href="/login" variant="primary" size="lg" fullWidth>
          Přihlásit se
        </LinkButton>
      )}

      {status === "error" && errorCode === "claim_required" && (
        <LinkButton href="/dokoncit-ucet" variant="primary" size="lg" fullWidth>
          Dokončit účet
        </LinkButton>
      )}

      {status === "error" && errorCode !== "claim_required" && (
        <form onSubmit={handleResend} className="flex flex-col gap-3">
          <p className="text-sm text-ink-700">
            Pošleme ti nový odkaz pro ověření e-mailu.
          </p>
          <Field label="E-mail" htmlFor="resend-email">
            <Input
              id="resend-email"
              type="email"
              autoComplete="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
          </Field>
          <Button
            type="submit"
            variant="secondary"
            size="md"
            loading={resending}
            disabled={resending || !email.trim()}
          >
            {resending ? "Odesílám…" : "Poslat nový odkaz"}
          </Button>
          {resentNotice && (
            <p className="text-xs text-ink-700">{resentNotice}</p>
          )}
        </form>
      )}
    </AuthShell>
  );
}
