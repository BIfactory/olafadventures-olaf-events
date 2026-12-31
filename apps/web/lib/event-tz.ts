/** Výchozí pásmo akcí, když akce pásmo nemá nebo ho prostředí nezná. */
const DEFAULT_TZ = "Europe/Prague";

/** Platné IANA pásmo akce, jinak výchozí. */
export function eventTz(tz?: string | null): string {
  if (!tz) return DEFAULT_TZ;
  try {
    new Intl.DateTimeFormat("cs-CZ", { timeZone: tz });
    return tz;
  } catch {
    return DEFAULT_TZ;
  }
}

/** Kalendářní den okamžiku `d` v pásmu akce (měsíc 1–12). Nezávisí na
 *  pásmu prohlížeče ani serveru. */
export function dayInTz(
  d: Date,
  tz?: string | null,
): { day: number; month: number; year: number } {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: eventTz(tz),
    year: "numeric",
    month: "numeric",
    day: "numeric",
  }).formatToParts(d);
  const get = (type: string) => Number(parts.find((p) => p.type === type)?.value);
  return { day: get("day"), month: get("month"), year: get("year") };
}

/** Připadají oba okamžiky v pásmu akce na stejný den? */
export function isSameDayInTz(a: Date, b: Date, tz?: string | null): boolean {
  const x = dayInTz(a, tz);
  const y = dayInTz(b, tz);
  return x.day === y.day && x.month === y.month && x.year === y.year;
}
