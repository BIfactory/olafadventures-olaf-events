"use client";

import Link from "next/link";
import { FormEvent, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Alert, Card, CardSection } from "@/components/ui/card";
import { DateTimeField } from "@/components/ui/date-time-field";
import { Field, Input } from "@/components/ui/field";
import { ShareButton } from "@/components/ui/share-button";
import { ApiError, type Event as OlafEvent, events } from "@/lib/api";

/** Časové pásmo akce; zadaný čas se chápe jako čas v tomto pásmu. */
const EVENT_TZ = "Europe/Prague";

/** Posun pásma `tz` vůči UTC (ms) v okamžiku `ts`. */
function tzOffset(ts: number, tz: string): number {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: tz,
    hourCycle: "h23",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).formatToParts(new Date(ts));
  const get = (type: string) => Number(parts.find((p) => p.type === type)?.value);
  return Date.UTC(get("year"), get("month") - 1, get("day"), get("hour"), get("minute")) - ts;
}

/** "2026-07-16T17:00" (čas v pásmu akce) → ISO v UTC, nezávisle na pásmu prohlížeče. */
function fromLocalInput(value: string, tz: string = EVENT_TZ): string {
  if (!value) return "";
  const [date, time = "00:00"] = value.split("T");
  const [y, m, d] = date.split("-").map(Number);
  const [hh, mm] = time.split(":").map(Number);
  const wall = Date.UTC(y, m - 1, d, hh, mm);
  let ts = wall - tzOffset(wall, tz);
  ts = wall - tzOffset(ts, tz); // upřesnění kolem změny času
  return new Date(ts).toISOString();
}

const TEXTAREA =
  "rounded-md border border-border bg-surface px-3 py-2 text-sm focus-ring";

function errorText(err: unknown): string {
  if (!(err instanceof ApiError)) return "Akci se nepodařilo uložit.";
  const parts = Object.entries(err.data ?? {}).map(([key, value]) => {
    const text = Array.isArray(value) ? value.join(" ") : String(value);
    return key === "detail" || key === "non_field_errors" ? text : `${key}: ${text}`;
  });
  return parts.join(" · ") || err.message;
}

interface Props {
  workspaceSlug: string;
}

/**
 * Zjednodušená tvorba akce (PRD B1–B3). Jen základ: název, datum a čas,
 * místo, odkaz na trasu a krátký popis. Po uložení vznikne hotová
 * stránka akce a odkaz ke sdílení; další funkce se doplňují v editoru
 * do stejné akce. Akce není automaticky veřejná – uživatel volí sám.
 */
export function SimpleEventForm({ workspaceSlug }: Props) {
  const [title, setTitle] = useState("");
  const [startsAt, setStartsAt] = useState("");
  const [endsAt, setEndsAt] = useState("");
  const [location, setLocation] = useState("");
  const [mapUrl, setMapUrl] = useState("");
  const [description, setDescription] = useState("");
  const [publish, setPublish] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<OlafEvent | null>(null);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      const event = await events.createSimple(workspaceSlug, {
        title,
        starts_at: fromLocalInput(startsAt),
        ends_at: endsAt ? fromLocalInput(endsAt) : null,
        tz: EVENT_TZ,
        location_text: location,
        map_url: mapUrl,
        description,
        publish,
      });
      setCreated(event);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSaving(false);
    }
  }

  if (created) {
    return <SimpleEventCreated event={created} onChange={setCreated} />;
  }

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-6">
      <Card>
        <CardSection>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div className="sm:col-span-2">
              <Field label="Název *" htmlFor="simple-title">
                <Input
                  id="simple-title"
                  required
                  maxLength={200}
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder="Sobotní výlet na Lysou horu"
                />
              </Field>
            </div>
            <Field label="Začátek *" htmlFor="simple-starts">
              <DateTimeField
                id="simple-starts"
                required
                value={startsAt}
                onChange={setStartsAt}
              />
            </Field>
            <Field
              label="Konec"
              htmlFor="simple-ends"
              hint="Nepovinné – jinak 3 hodiny od začátku."
            >
              <DateTimeField
                id="simple-ends"
                value={endsAt}
                onChange={setEndsAt}
              />
            </Field>
            <div className="sm:col-span-2">
              <Field label="Místo" htmlFor="simple-location" hint='např. "Parkoviště Ostravice"'>
                <Input
                  id="simple-location"
                  maxLength={300}
                  value={location}
                  onChange={(e) => setLocation(e.target.value)}
                />
              </Field>
            </div>
            <div className="sm:col-span-2">
              <Field
                label="Odkaz na mapu nebo trasu"
                htmlFor="simple-map"
                hint="Mapy.cz, Mapy.com nebo Google Maps (i krátký odkaz)."
              >
                <Input
                  id="simple-map"
                  type="url"
                  maxLength={500}
                  value={mapUrl}
                  onChange={(e) => setMapUrl(e.target.value)}
                  placeholder="https://mapy.cz/s/…"
                />
              </Field>
            </div>
            <div className="sm:col-span-2">
              <Field label="Krátký popis" htmlFor="simple-desc">
                <textarea
                  id="simple-desc"
                  rows={3}
                  maxLength={2000}
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Vyrážíme v 9:00, zpátky odpoledne. Vezměte si svačinu."
                  className={TEXTAREA}
                />
              </Field>
            </div>
          </div>
        </CardSection>
      </Card>

      <Card>
        <CardSection>
          <fieldset>
            <legend className="text-sm font-medium text-ink-900">Kdo akci uvidí</legend>
            <div className="mt-2 flex flex-col gap-2 text-sm">
              <label className="flex items-start gap-2">
                <input
                  type="radio"
                  name="simple-visibility"
                  checked={!publish}
                  onChange={() => setPublish(false)}
                  className="mt-1 accent-brand"
                />
                <span>
                  <strong>Zatím jen já</strong> – uloží se jako koncept, zveřejníš ho, až budeš chtít.
                </span>
              </label>
              <label className="flex items-start gap-2">
                <input
                  type="radio"
                  name="simple-visibility"
                  checked={publish}
                  onChange={() => setPublish(true)}
                  className="mt-1 accent-brand"
                />
                <span>
                  <strong>Zveřejnit hned</strong> – stránku uvidí každý, kdo ji najde nebo dostane odkaz (i ve veřejných přehledech akcí). Odkaz můžeš hned poslat.
                </span>
              </label>
            </div>
          </fieldset>
        </CardSection>
      </Card>

      {error && <Alert variant="danger">{error}</Alert>}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <Link href="/tvurce/akce/new/rozsireny" className="text-sm text-ink-500 underline">
          Rozšířený formulář se všemi možnostmi
        </Link>
        <Button type="submit" loading={saving}>
          Vytvořit akci
        </Button>
      </div>
    </form>
  );
}

const OPTIONAL_SECTIONS: { label: string; hint: string; tab: string }[] = [
  { label: "Přihlášky a kapacita", hint: "registrace, limit míst, čekací listina, schvalování", tab: "detaily" },
  { label: "Platby", hint: "cena, platební údaje, faktury", tab: "detaily" },
  { label: "Program a obsah stránky", hint: "program po dnech, praktické informace, ubytování, FAQ, vybavení", tab: "obsah" },
  { label: "Fotky", hint: "galerie akce", tab: "galerie" },
  { label: "Dokumenty a dotazník", hint: "povinné dokumenty, údaje od účastníků", tab: "detaily" },
];

function SimpleEventCreated({
  event,
  onChange,
}: {
  event: OlafEvent;
  onChange: (event: OlafEvent) => void;
}) {
  const [publishing, setPublishing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  // Po vytvoření přesune fokus na výsledek (čtečky oznámí úspěch).
  useEffect(() => {
    headingRef.current?.focus();
  }, []);
  const editBase = `/tvurce/akce/${event.workspace_slug}/${event.slug}/edit`;
  const pagePath = `/${event.workspace_slug}/e/${event.slug}`;
  const shareUrl = `/e/${event.public_id}`;
  const published = event.status === "published";
  // Odkaz pro kohokoli jen u zveřejněné akce s viditelností „kdokoli s odkazem“.
  const shareable = published && event.visibility === "public";

  async function publishNow() {
    setPublishing(true);
    setError(null);
    try {
      onChange(
        await events.update(event.workspace_slug, event.slug, { status: "published" }),
      );
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPublishing(false);
    }
  }

  return (
    <div className="flex flex-col gap-6">
      <Card>
        <CardSection>
          <p role="status" className="text-sm font-medium text-brand">Hotovo</p>
          <h2
            ref={headingRef}
            tabIndex={-1}
            className="mt-1 text-2xl font-semibold text-ink-900 outline-none"
          >
            {event.title}
          </h2>
          <p className="mt-2 text-sm text-ink-500">
            Stránka akce je připravená{published ? " a zveřejněná." : " jako koncept – zatím ji vidíš jen ty."}
          </p>
          {shareable ? (
            <div className="mt-4 flex flex-wrap items-center gap-3">
              <code
                data-testid="simple-share-url"
                className="rounded-md bg-surface-muted px-3 py-2 text-sm text-ink-900"
              >
                {typeof window !== "undefined" ? window.location.origin : ""}
                {shareUrl}
              </code>
              <ShareButton url={shareUrl} title={event.title} label="Sdílet odkaz" />
            </div>
          ) : published ? (
            <p className="mt-4 text-sm text-ink-500">
              Akce je jen pro pozvané; odkaz pro kohokoli se nevydává.
            </p>
          ) : (
            <div className="mt-4 flex flex-col gap-2">
              <p className="text-sm text-ink-500">
                Odkaz ke sdílení dostaneš po zveřejnění. Do té doby by ostatní viděli jen upozornění, že akce není zveřejněná.
              </p>
              <div>
                <Button type="button" onClick={publishNow} loading={publishing}>
                  Zveřejnit a získat odkaz
                </Button>
              </div>
            </div>
          )}
          {error && (
            <div className="mt-3">
              <Alert variant="danger">{error}</Alert>
            </div>
          )}
          <div className="mt-4 flex flex-wrap gap-4 text-sm">
            <Link href={pagePath} className="font-medium text-brand underline">
              Zobrazit stránku akce
            </Link>
            <Link href={editBase} className="text-ink-500 underline">
              Otevřít v editoru
            </Link>
          </div>
        </CardSection>
      </Card>

      <Card>
        <CardSection>
          <h3 className="text-base font-semibold text-ink-900">Chceš přidat víc?</h3>
          <p className="mt-1 text-sm text-ink-500">
            Volitelné části se přidávají do stejné akce, kdykoli později.
          </p>
          <ul className="mt-4 flex flex-col gap-3">
            {OPTIONAL_SECTIONS.map((section) => (
              <li key={section.label}>
                <Link href={`${editBase}/${section.tab}`} className="font-medium text-ink-900 underline">
                  {section.label}
                </Link>
                <span className="text-sm text-ink-500"> – {section.hint}</span>
              </li>
            ))}
          </ul>
        </CardSection>
      </Card>
    </div>
  );
}
