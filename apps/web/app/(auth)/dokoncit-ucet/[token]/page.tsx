"use client";

import Link from "next/link";
import { FormEvent, use, useEffect, useState } from "react";

import { AuthShell } from "@/components/ui/auth-shell";
import { Button, LinkButton } from "@/components/ui/button";
import { Alert } from "@/components/ui/card";
import { Field } from "@/components/ui/field";
import { PasswordInput } from "@/components/ui/password-input";
import { ApiError, auth } from "@/lib/api";

type Preview = Awaited<ReturnType<typeof auth.previewClaimAccount>>;

/**
 * Dokončení účtu hosta odkazem ze schránky: nastavení hesla a volba
 * komunit z potvrzených registrací. Veřejná komunita → člen hned,
 * neveřejná / soukromá → žádost, kterou schvaluje správce.
 */
export default function ClaimAccountPage({
  params,
}: {
  params: Promise<{ token: string }>;
}) {
  const { token } = use(params);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const p = await auth.previewClaimAccount(token);
        if (cancelled) return;
        setPreview(p);
        // Nic předem nezaškrtáváme: komunity vychází z registrací na
        // tenhle e-mail a o členství má rozhodnout vlastník schránky.
      } catch (err) {
        if (cancelled) return;
        setLoadError(
          err instanceof ApiError
            ? err.message
            : "Odkaz se nepodařilo ověřit.",
        );
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [token]);

  function toggle(id: number) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await auth.claimAccount(token, password, [...selected]);
      // Backend nastavil session — plná navigace, ať ji fetch vrstva převezme.
      window.location.assign("/dashboard");
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.firstFieldError() ?? err.message
          : "Něco se pokazilo. Zkus to prosím znovu.",
      );
      setSubmitting(false);
    }
  }

  if (loadError) {
    return (
      <AuthShell title="Odkaz nefunguje" subtitle={loadError}>
        <LinkButton href="/dokoncit-ucet" variant="primary" size="lg" fullWidth>
          Poslat nový odkaz
        </LinkButton>
      </AuthShell>
    );
  }

  if (!preview) {
    return (
      <AuthShell title="Chviličku…" subtitle="Ověřujeme odkaz.">
        {null}
      </AuthShell>
    );
  }

  return (
    <AuthShell
      title="Dokonči svůj účet"
      subtitle={
        <>
          Účet pro <strong>{preview.email}</strong>. Nastav si heslo — registrace
          na akce ti zůstanou.
        </>
      }
      footer={
        <Link href="/login" className="underline">
          Zpět na přihlášení
        </Link>
      }
    >
      <form onSubmit={onSubmit} className="flex flex-col gap-4">
        <Field
          label="Heslo"
          htmlFor="password"
          hint="Aspoň 10 znaků. Browser ti nabídne vygenerovat silné heslo."
        >
          <PasswordInput
            id="password"
            name="new-password"
            required
            minLength={10}
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </Field>

        {preview.communities.length > 0 && (
          <fieldset className="flex flex-col gap-2">
            <legend className="mb-1 text-sm font-medium text-ink-900">
              Komunity tvých akcí
            </legend>
            <p className="text-xs text-ink-500">
              Zaškrtni komunity, kam se chceš přidat. Bez zaškrtnutí se
              nepřidáš — na akcích zůstaneš přihlášený/á.
            </p>
            {preview.communities.map((c) => (
              <label
                key={c.workspace_id}
                className="flex items-start gap-2 rounded-md border border-border p-3 text-sm text-ink-700"
              >
                <input
                  type="checkbox"
                  checked={selected.has(c.workspace_id)}
                  onChange={() => toggle(c.workspace_id)}
                  className="mt-0.5 h-4 w-4 rounded border-border text-brand focus-ring"
                />
                <span className="min-w-0">
                  <strong className="font-medium text-ink-900">
                    {c.workspace_name}
                  </strong>
                  <span className="block text-xs text-ink-500">
                    {c.status === "active"
                      ? "Staneš se členem."
                      : "Pošleme žádost o členství — schvaluje správce."}
                  </span>
                  <span className="block break-words text-xs text-ink-500">
                    Z registrace: {c.events.join(", ")}
                  </span>
                </span>
              </label>
            ))}
          </fieldset>
        )}

        {error && <Alert variant="danger">{error}</Alert>}

        <Button
          type="submit"
          variant="primary"
          size="lg"
          fullWidth
          loading={submitting}
        >
          {submitting ? "Ukládám…" : "Dokončit účet"}
        </Button>
      </form>
    </AuthShell>
  );
}
