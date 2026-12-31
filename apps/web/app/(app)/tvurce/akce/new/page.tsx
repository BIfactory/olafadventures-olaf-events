"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { SimpleEventForm } from "@/components/simple-event-form";
import { Breadcrumbs } from "@/components/ui/breadcrumbs";
import { Alert } from "@/components/ui/card";
import { ApiError, type Workspace, workspaces } from "@/lib/api";

/**
 * Nová akce – výchozí je zjednodušená tvorba (PRD B1–B3): pár údajů,
 * hotová stránka a odkaz ke sdílení. Akce vzniká v osobním prostoru
 * (stejně jako u rozšířeného formuláře); komunity, přihlášky, platby
 * a další části se doplňují později v editoru stejné akce. Rozšířený
 * formulář se všemi možnostmi zůstává na /tvurce/akce/new/rozsireny.
 */
export default function NewEventPage() {
  const router = useRouter();
  const [home, setHome] = useState<Workspace | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const personal = await workspaces.personal();
        if (!cancelled) setHome(personal);
      } catch (err) {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login?next=/tvurce/akce/new");
          return;
        }
        setError(
          err instanceof ApiError ? err.message : "Nepovedlo se připravit novou akci.",
        );
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [router]);

  const crumbs = [{ label: "Akce", href: "/tvurce/akce" }, { label: "Nová akce" }];

  if (error) return <Alert variant="danger">{error}</Alert>;
  if (!home) {
    return (
      <div className="flex justify-center py-12">
        <span className="inline-flex h-8 w-8 animate-spin rounded-full border-2 border-border-strong border-t-brand" />
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-6">
      <Breadcrumbs items={crumbs} />
      <header>
        <p className="text-sm font-medium text-brand">Nová akce</p>
        <h1 className="mt-1 text-3xl font-semibold tracking-tight text-ink-900">
          Vytvoř akci za minutu
        </h1>
        <p className="mt-2 text-ink-500">
          Vyplň základ a dostaneš hotovou stránku akce s odkazem ke sdílení.
          Přihlášky, platby, program a další části můžeš přidat kdykoli později.{" "}
          <Link href="/tvurce/akce/new/rozsireny" className="underline">
            Potřebuješ všechno hned? Rozšířený formulář.
          </Link>
        </p>
      </header>
      <SimpleEventForm workspaceSlug={home.slug} />
    </div>
  );
}
