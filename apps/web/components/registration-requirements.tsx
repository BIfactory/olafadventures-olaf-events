"use client";

import { useEffect, useState } from "react";

import {
  type RegistrationRequirements,
  events,
  formatEventPrice,
} from "@/lib/api";

type Target = "platba" | "dokumenty";

interface Props {
  workspaceSlug: string;
  eventSlug: string;
  /** Změna hodnoty vynutí nové načtení (např. po nahrání dokumentu). */
  reloadKey: number;
  /** Přepne na příslušnou sekci registrace (Platba / Dokumenty). */
  onGoTo: (target: Target) => void;
}

const DOC_STATE: Record<
  RegistrationRequirements["documents"][number]["state"],
  { label: string; tone: string }
> = {
  missing: { label: "Chybí", tone: "bg-warning/15 text-warning" },
  rejected: { label: "Zamítnuto", tone: "bg-danger-soft text-danger" },
  pending: { label: "Čeká na kontrolu", tone: "bg-surface-muted text-ink-700" },
  verified: { label: "Schváleno", tone: "bg-success/15 text-success" },
};

/**
 * Přehled všeho, co účastník musí k registraci splnit — smlouva,
 * dokumenty, platba. Data i počet otevřených položek počítá backend
 * stejně jako dashboard „Čeká na tebe" (`events.requirements`).
 * Skryje se, když se požadavky na registraci nevztahují (zrušená,
 * organizátor) nebo když akce žádné nemá.
 */
export function RegistrationRequirementsCard({
  workspaceSlug,
  eventSlug,
  reloadKey,
  onGoTo,
}: Props) {
  const [req, setReq] = useState<RegistrationRequirements | null>(null);

  useEffect(() => {
    let cancelled = false;
    events
      .myRequirements(workspaceSlug, eventSlug)
      .then((r) => {
        if (!cancelled) setReq(r);
      })
      .catch(() => {
        if (!cancelled) setReq(null);
      });
    return () => {
      cancelled = true;
    };
  }, [workspaceSlug, eventSlug, reloadKey]);

  if (!req || !req.applies) return null;
  const { contract, payment, documents } = req;
  if (!contract && !payment && documents.length === 0) return null;

  return (
    <section
      id="pozadavky"
      className="rounded-2xl border border-border bg-surface p-5 shadow-sm"
    >
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <h3 className="text-base font-semibold text-ink-900">
          Co je potřeba splnit
        </h3>
        {req.open_count > 0 ? (
          <span className="inline-flex rounded-full bg-warning/15 px-3 py-0.5 text-xs font-semibold text-warning">
            Zbývá splnit: {req.open_count}
          </span>
        ) : contract && contract.status !== "signed" ? (
          // Účastník teď nic udělat nemůže, smlouvu ale ještě nemá
          // podepsanou — čeká se na organizátora.
          <span className="inline-flex rounded-full bg-surface-muted px-3 py-0.5 text-xs font-semibold text-ink-700">
            Čeká na organizátora
          </span>
        ) : (
          <span className="inline-flex rounded-full bg-success/15 px-3 py-0.5 text-xs font-semibold text-success">
            Vše splněno
          </span>
        )}
      </div>

      <ul className="mt-4 flex flex-col divide-y divide-border">
        {contract && <ContractRow contract={contract} />}

        {documents.map((d) => (
          <li
            key={d.key}
            className="flex flex-col gap-2 py-3 sm:flex-row sm:items-center sm:justify-between"
          >
            <div className="min-w-0">
              <p className="text-sm font-medium text-ink-900">{d.label}</p>
              {d.state === "rejected" && (
                <p className="mt-0.5 break-words text-xs text-danger">
                  Organizátor dokument zamítl
                  {d.reject_reason ? `: ${d.reject_reason}` : "."} Nahraj
                  prosím opravený soubor.
                </p>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-2">
              <StateBadge {...DOC_STATE[d.state]} />
              {(d.state === "missing" || d.state === "rejected") && (
                <ActionButton onClick={() => onGoTo("dokumenty")}>
                  {d.state === "rejected" ? "Nahrát opravu" : "Nahrát"}
                </ActionButton>
              )}
            </div>
          </li>
        ))}

        {payment && (
          <li className="flex flex-col gap-2 py-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="min-w-0">
              <p className="text-sm font-medium text-ink-900">Platba</p>
              {payment.amount && (
                <p className="mt-0.5 text-xs text-ink-500">
                  {formatEventPrice(payment.amount, payment.currency)}
                </p>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-2">
              <StateBadge
                {...(payment.needs_action
                  ? { label: "Čeká na platbu", tone: "bg-warning/15 text-warning" }
                  : payment.status === "paid"
                    ? { label: "Zaplaceno", tone: "bg-success/15 text-success" }
                    : payment.status === "refunded"
                      ? { label: "Vráceno", tone: "bg-surface-muted text-ink-700" }
                      : { label: "Bez platby", tone: "bg-surface-muted text-ink-700" })}
              />
              {payment.needs_action && (
                <ActionButton onClick={() => onGoTo("platba")}>
                  Zaplatit
                </ActionButton>
              )}
            </div>
          </li>
        )}
      </ul>
    </section>
  );
}

function ContractRow({
  contract,
}: {
  contract: NonNullable<RegistrationRequirements["contract"]>;
}) {
  const s = contract.status;
  const canSign = s === "sent" && contract.signing_url.startsWith("https://");
  const badge =
    s === "signed"
      ? { label: "Podepsáno", tone: "bg-success/15 text-success" }
      : s === "sent"
        ? { label: "Čeká na podpis", tone: "bg-warning/15 text-warning" }
        : s === "expired"
          ? { label: "Vypršelo", tone: "bg-danger-soft text-danger" }
          : s === "rejected"
            ? { label: "Nepodepsáno", tone: "bg-danger-soft text-danger" }
            : { label: "Připravuje se", tone: "bg-surface-muted text-ink-700" };
  const note =
    s === "signed"
      ? contract.signed_at
        ? `Podepsáno ${new Date(contract.signed_at).toLocaleDateString("cs-CZ")}.`
        : ""
      : s === "sent"
        ? canSign
          ? "Smlouvu podepíšeš elektronicky u poskytovatele podpisu."
          : "Odkaz k podpisu ti přišel e-mailem."
        : s === "expired"
          ? "Odkaz k podpisu vypršel. Požádej organizátora o nové zaslání."
          : s === "rejected"
            ? "Smlouva nebyla podepsána. Požádej organizátora o nové zaslání."
            : "Organizátor ti smlouvu pošle k podpisu e-mailem.";
  return (
    <li className="flex flex-col gap-2 py-3 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0">
        <p className="text-sm font-medium text-ink-900">Smlouva</p>
        {note && <p className="mt-0.5 text-xs text-ink-500">{note}</p>}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <StateBadge {...badge} />
        {canSign && (
          <a
            href={contract.signing_url}
            target="_blank"
            rel="noopener noreferrer"
            className="rounded-md border border-border bg-surface px-3 py-1.5 text-xs font-medium text-ink-700 hover:bg-surface-muted focus-ring"
          >
            Podepsat smlouvu ↗
          </a>
        )}
      </div>
    </li>
  );
}

function StateBadge({ label, tone }: { label: string; tone: string }) {
  return (
    <span
      className={`inline-flex whitespace-nowrap rounded-full px-3 py-0.5 text-xs font-semibold ${tone}`}
    >
      {label}
    </span>
  );
}

function ActionButton({
  onClick,
  children,
}: {
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="rounded-md border border-border bg-surface px-3 py-1.5 text-xs font-medium text-ink-700 hover:bg-surface-muted focus-ring"
    >
      {children}
    </button>
  );
}
