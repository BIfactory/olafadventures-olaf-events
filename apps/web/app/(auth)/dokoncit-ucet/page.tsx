"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { FormEvent, Suspense, useState } from "react";

import { AuthShell } from "@/components/ui/auth-shell";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/card";
import { Field, Input } from "@/components/ui/field";
import { ApiError, auth } from "@/lib/api";

/**
 * Začátek dokončení účtu hosta (registrace na akci bez účtu). Odkaz sem
 * vede z potvrzovacího e-mailu a z obrazovky po registraci. Stránka jen
 * nechá poslat jednorázový odkaz do schránky — heslo se nastavuje až
 * na `/dokoncit-ucet/[token]`, takže účet dokončí jen vlastník e-mailu.
 */
export default function ClaimStartPage() {
  return (
    <Suspense fallback={null}>
      <ClaimStartForm />
    </Suspense>
  );
}

function ClaimStartForm() {
  const searchParams = useSearchParams();
  const [email, setEmail] = useState(searchParams.get("email") ?? "");
  const [submitting, setSubmitting] = useState(false);
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await auth.requestClaimAccount(email.trim());
      setSent(true);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.firstFieldError() ?? err.message
          : "Něco se pokazilo. Zkus to prosím znovu.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  if (sent) {
    return (
      <AuthShell
        title="Zkontroluj e-mail"
        subtitle={
          <>
            Pokud k adrese <strong>{email.trim()}</strong> máme registraci
            bez účtu, poslali jsme na ni odkaz. Po kliknutí si nastavíš
            heslo a účet dokončíš. Odkaz platí 24 hodin.
          </>
        }
        footer={
          <Link href="/login" className="underline">
            Zpět na přihlášení
          </Link>
        }
      >
        <p className="text-sm text-ink-500">
          Nic nepřišlo? Mrkni do spamu, případně si odkaz nech poslat znovu.
        </p>
      </AuthShell>
    );
  }

  return (
    <AuthShell
      title="Dokonči svůj účet"
      subtitle="Na akci už jsi přihlášený/á. Pošleme ti na e-mail odkaz, kde si nastavíš heslo — registrace ti zůstanou."
      footer={
        <>
          Účet už máš?{" "}
          <Link href="/login" className="font-medium text-ink-900 underline">
            Přihlas se
          </Link>
        </>
      }
    >
      <form onSubmit={onSubmit} className="flex flex-col gap-4">
        <Field label="E-mail z registrace" htmlFor="email">
          <Input
            id="email"
            name="email"
            type="email"
            required
            autoComplete="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
        </Field>
        {error && <Alert variant="danger">{error}</Alert>}
        <Button
          type="submit"
          variant="primary"
          size="lg"
          fullWidth
          loading={submitting}
        >
          {submitting ? "Odesílám…" : "Poslat odkaz"}
        </Button>
      </form>
    </AuthShell>
  );
}
