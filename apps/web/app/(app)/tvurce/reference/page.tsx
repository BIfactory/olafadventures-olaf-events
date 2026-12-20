"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { useEffect } from "react";

import { Alert } from "@/components/ui/card";
import { ApiError, type EventFeedback, events } from "@/lib/api";
import { EVENT_TYPE_OPTIONS, EVENT_TYPE_UNSET_LABEL } from "@/lib/event-types";

type FilterState = {
  publicOnly: boolean;
  minRating: number;
  query: string;
  /** Klíč akce `${workspace_slug}/${event_slug}`; "" = všechny akce. */
  eventKey: string;
  /** Typ akce; "" = všechny typy, UNSET_TYPE = Neurčeno. */
  eventType: string;
};

const UNSET_TYPE = "__neurceno__";

const EMPTY_FILTER: FilterState = {
  publicOnly: false,
  minRating: 1,
  query: "",
  eventKey: "",
  eventType: "",
};

const eventKeyOf = (r: EventFeedback) => `${r.workspace_slug}/${r.event_slug}`;

/**
 * Reference — přehled všech zpětných vazeb napříč akcemi. Owner tady
 * jedním pohledem vidí, které kartičky jsou zveřejněné na landing
 * stránkách akcí (`is_public=True`) a rychle toggluje. Klik na řádek
 * navádí zpět na cockpit té akce.
 */
export default function ReferencesPage() {
  const [rows, setRows] = useState<EventFeedback[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<FilterState>(EMPTY_FILTER);
  const [busyIds, setBusyIds] = useState<Set<number>>(new Set());

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const list = await events.allReferences();
        if (cancelled) return;
        setRows(list);
      } catch (err) {
        if (cancelled) return;
        setError(err instanceof ApiError ? err.message : "Načtení selhalo.");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const filtered = useMemo(() => {
    if (!rows) return null;
    const q = filter.query.trim().toLowerCase();
    return rows.filter((r) => {
      if (filter.eventKey && eventKeyOf(r) !== filter.eventKey) return false;
      if (filter.eventType && (r.event_type || UNSET_TYPE) !== filter.eventType) return false;
      if (filter.publicOnly && !r.is_public) return false;
      if (r.rating < filter.minRating) return false;
      if (q) {
        const hay = `${r.name} ${r.event_title} ${r.went_well}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [rows, filter]);

  // Akce, ke kterým existuje aspoň jedna zpětná vazba — z dat, která
  // backend vrací jen pro komunity tvůrce. Stejný název ve více
  // komunitách rozlišíme slugem komunity.
  const eventOptions = useMemo(() => {
    if (!rows) return [];
    const byKey = new Map<string, { key: string; title: string; ws: string; count: number }>();
    for (const r of rows) {
      const key = eventKeyOf(r);
      const cur = byKey.get(key);
      if (cur) cur.count += 1;
      else byKey.set(key, { key, title: r.event_title, ws: r.workspace_slug, count: 1 });
    }
    const list = [...byKey.values()];
    const titleCount = new Map<string, number>();
    for (const o of list) titleCount.set(o.title, (titleCount.get(o.title) ?? 0) + 1);
    return list
      .map((o) => ({
        key: o.key,
        label: `${o.title}${(titleCount.get(o.title) ?? 0) > 1 ? ` (${o.ws})` : ""} · ${o.count}`,
      }))
      .sort((a, b) => a.label.localeCompare(b.label, "cs"));
  }, [rows]);

  // Typy akcí, které se v referencích vyskytují (v pořadí číselníku),
  // „Neurčeno“ na konci.
  const typeOptions = useMemo(() => {
    if (!rows) return [];
    const counts = new Map<string, number>();
    for (const r of rows) {
      const k = r.event_type || UNSET_TYPE;
      counts.set(k, (counts.get(k) ?? 0) + 1);
    }
    const opts = EVENT_TYPE_OPTIONS.filter((o) => counts.has(o.value)).map((o) => ({
      value: o.value as string,
      label: `${o.label} · ${counts.get(o.value)}`,
    }));
    if (counts.has(UNSET_TYPE)) {
      opts.push({ value: UNSET_TYPE, label: `${EVENT_TYPE_UNSET_LABEL} · ${counts.get(UNSET_TYPE)}` });
    }
    return opts;
  }, [rows]);

  const filterActive =
    filter.query.trim() !== "" ||
    filter.minRating !== EMPTY_FILTER.minRating ||
    filter.publicOnly ||
    filter.eventKey !== "" ||
    filter.eventType !== "";

  async function togglePublish(row: EventFeedback) {
    if (busyIds.has(row.id)) return;
    setBusyIds((prev) => new Set(prev).add(row.id));
    const previous = row;
    const optimistic = { ...row, is_public: !row.is_public };
    setRows((prev) =>
      prev ? prev.map((x) => (x.id === row.id ? optimistic : x)) : prev,
    );
    try {
      const updated = await events.publishFeedback(
        row.workspace_slug,
        row.event_slug,
        row.id,
        optimistic.is_public,
      );
      setRows((prev) =>
        prev ? prev.map((x) => (x.id === row.id ? updated : x)) : prev,
      );
    } catch (err) {
      setRows((prev) =>
        prev ? prev.map((x) => (x.id === row.id ? previous : x)) : prev,
      );
      setError(err instanceof ApiError ? err.message : "Publikace selhala.");
    } finally {
      setBusyIds((prev) => {
        const next = new Set(prev);
        next.delete(row.id);
        return next;
      });
    }
  }

  if (error) return <Alert variant="danger">{error}</Alert>;
  if (rows === null) {
    return (
      <div className="flex justify-center py-12">
        <span className="inline-flex h-8 w-8 animate-spin rounded-full border-2 border-border-strong border-t-brand" />
      </div>
    );
  }

  const publicCount = rows.filter((r) => r.is_public).length;
  const avgRating =
    rows.length > 0
      ? rows.reduce((s, r) => s + r.rating, 0) / rows.length
      : null;

  return (
    <div className="flex flex-col gap-6">
      <header className="flex flex-col gap-1">
        <p className="text-sm font-medium text-brand">Reference</p>
        <h1 className="text-3xl font-semibold tracking-tight text-ink-900">
          Zpětné vazby napříč akcemi
        </h1>
        <p className="text-sm text-ink-500">
          {rows.length === 0
            ? "Zatím nikdo neposlal žádnou zpětnou vazbu."
            : (
                <>
                  {rows.length} odpově
                  {rows.length === 1
                    ? "ď"
                    : rows.length < 5
                      ? "di"
                      : "dí"}
                  {avgRating !== null && (
                    <>
                      {" "}
                      · průměr{" "}
                      <strong className="text-ink-900">
                        {avgRating.toFixed(1)}
                      </strong>
                      /5
                    </>
                  )}
                  {" · "}
                  <strong className="text-ink-900">{publicCount}</strong>{" "}
                  zveřejněno
                </>
              )}
        </p>
      </header>

      {rows.length > 0 && (
        <div className="flex flex-wrap items-center gap-3 rounded-md border border-border bg-surface p-3 text-sm">
          <label className="flex min-w-0 max-w-full items-center gap-2">
            <span className="shrink-0 text-ink-500">Akce:</span>
            <select
              value={filter.eventKey}
              onChange={(e) => setFilter({ ...filter, eventKey: e.target.value })}
              aria-label="Filtr podle akce"
              className="min-w-0 max-w-full truncate rounded-md border border-border bg-surface px-2 py-1.5 text-sm sm:max-w-xs"
            >
              <option value="">Všechny akce</option>
              {eventOptions.map((o) => (
                <option key={o.key} value={o.key}>
                  {o.label}
                </option>
              ))}
            </select>
          </label>
          <label className="flex min-w-0 max-w-full items-center gap-2">
            <span className="shrink-0 text-ink-500">Typ:</span>
            <select
              value={filter.eventType}
              onChange={(e) => setFilter({ ...filter, eventType: e.target.value })}
              aria-label="Filtr podle typu akce"
              className="min-w-0 max-w-full truncate rounded-md border border-border bg-surface px-2 py-1.5 text-sm sm:max-w-xs"
            >
              <option value="">Všechny typy</option>
              {typeOptions.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </select>
          </label>
          <input
            type="search"
            placeholder="Hledat v textu / jménu / názvu akce…"
            value={filter.query}
            onChange={(e) => setFilter({ ...filter, query: e.target.value })}
            className="flex-1 min-w-[220px] rounded-md border border-border bg-surface px-3 py-1.5 text-sm focus-ring"
          />
          <label className="flex items-center gap-2">
            <span className="text-ink-500">Min hodnocení:</span>
            <select
              value={filter.minRating}
              onChange={(e) =>
                setFilter({ ...filter, minRating: Number(e.target.value) })
              }
              className="rounded-md border border-border bg-surface px-2 py-1.5 text-sm"
            >
              {[1, 2, 3, 4, 5].map((n) => (
                <option key={n} value={n}>
                  {n}★
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={filter.publicOnly}
              onChange={(e) =>
                setFilter({ ...filter, publicOnly: e.target.checked })
              }
              className="size-4 accent-brand"
            />
            <span>Jen zveřejněné</span>
          </label>
          {filterActive && (
            <button
              type="button"
              onClick={() => setFilter(EMPTY_FILTER)}
              className="text-sm font-medium text-ink-500 underline hover:text-ink-900"
            >
              Zrušit filtry
            </button>
          )}
        </div>
      )}

      {rows.length > 0 && filterActive && filtered && (
        <p className="text-xs text-ink-500" aria-live="polite">
          Zobrazeno {filtered.length} z {rows.length}
        </p>
      )}

      {filtered && filtered.length === 0 ? (
        <div className="rounded-md border border-dashed border-border-strong bg-surface-muted/40 p-6 text-sm text-ink-500">
          {rows.length === 0
            ? "Rozešli žádost o zpětnou vazbu z cockpitu akce a odpovědi se objeví tady."
            : (
                <>
                  Filtrům nic neodpovídá.{" "}
                  <button
                    type="button"
                    onClick={() => setFilter(EMPTY_FILTER)}
                    className="font-medium text-ink-900 underline"
                  >
                    Zrušit filtry
                  </button>
                </>
              )}
        </div>
      ) : (
        <ul className="flex flex-col gap-3">
          {filtered?.map((r) => (
            <li
              key={r.id}
              className="flex flex-col gap-3 rounded-lg border border-border bg-surface p-4"
            >
              <div className="flex flex-wrap items-baseline justify-between gap-3">
                <div className="flex items-baseline gap-3">
                  <span className="text-2xl font-semibold text-ink-900 tabular-nums">
                    {r.rating}
                    <span className="text-sm text-ink-500">/5</span>
                  </span>
                  <div className="flex flex-col">
                    <span className="text-sm font-medium text-ink-900">
                      {r.name || r.email}
                    </span>
                    <Link
                      href={`/tvurce/akce/${r.workspace_slug}/${r.event_slug}/zpetne-vazby`}
                      className="text-xs text-ink-500 hover:text-ink-900"
                    >
                      {r.event_title} →
                    </Link>
                  </div>
                </div>
                <span className="text-xs text-ink-500">
                  {new Date(r.updated_at).toLocaleDateString("cs-CZ", {
                    day: "numeric",
                    month: "short",
                    year: "numeric",
                  })}
                </span>
              </div>

              {r.went_well && (
                <div className="rounded-md bg-surface-muted/50 px-3 py-2 text-sm text-ink-700">
                  <p className="text-[10px] font-semibold uppercase tracking-wide text-ink-500">
                    Co se povedlo
                  </p>
                  <p className="mt-1 whitespace-pre-line">{r.went_well}</p>
                </div>
              )}
              {r.could_improve && (
                <div className="rounded-md bg-surface-muted/30 px-3 py-2 text-sm text-ink-600">
                  <p className="text-[10px] font-semibold uppercase tracking-wide text-ink-500">
                    Co příště jinak (soukromé)
                  </p>
                  <p className="mt-1 whitespace-pre-line">{r.could_improve}</p>
                </div>
              )}

              <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-3">
                <label className="flex cursor-pointer items-center gap-2 text-sm text-ink-700">
                  <input
                    type="checkbox"
                    checked={r.is_public}
                    onChange={() => togglePublish(r)}
                    disabled={busyIds.has(r.id)}
                    className="size-4 accent-brand"
                  />
                  <span>
                    Zveřejnit jako referenci
                    {r.consented_to_publish ? (
                      <span className="ml-2 rounded-full bg-success/15 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-success">
                        se souhlasem
                      </span>
                    ) : (
                      <span className="ml-2 rounded-full bg-surface-muted px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-ink-500">
                        anonymizované jméno
                      </span>
                    )}
                  </span>
                </label>
                {r.is_public && (
                  <span className="text-xs text-ink-500">
                    Zobrazí se jako{" "}
                    <strong className="text-ink-700">
                      „{r.public_display_name}"
                    </strong>
                  </span>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
