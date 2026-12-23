/** Typ akce (C8) — musí odpovídat `Event.EVENT_TYPE_CHOICES` v backendu.
 *  Prázdná hodnota = „Neurčeno“. Jiný údaj než náročnost nebo komunita. */
export type EventType =
  | ""
  | "trip"
  | "training"
  | "trek"
  | "camp"
  | "course"
  | "race"
  | "other";

export const EVENT_TYPE_UNSET_LABEL = "Neurčeno";

export const EVENT_TYPE_OPTIONS: { value: Exclude<EventType, "">; label: string }[] = [
  { value: "trip", label: "Výlet / túra" },
  { value: "training", label: "Společný trénink / výběh" },
  { value: "trek", label: "Vícedenní trek / expedice" },
  { value: "camp", label: "Pobyt / kemp" },
  { value: "course", label: "Kurz / workshop" },
  { value: "race", label: "Závod" },
  { value: "other", label: "Jiné" },
];

export function eventTypeLabel(value: string | null | undefined): string {
  return (
    EVENT_TYPE_OPTIONS.find((o) => o.value === value)?.label ??
    EVENT_TYPE_UNSET_LABEL
  );
}
