import type { EventImage, PublicGearList } from "@/lib/api";
import type {
  BlockTone,
  EventBlock,
  OrganizerLookupEntry,
} from "@/lib/event-blocks";

import { Alert } from "@/components/ui/card";

import { DaysBlock } from "./days-block";
import { FaqBlock } from "./faq-block";
import { GalleryBlock } from "./gallery-block";
import { GearBlock } from "./gear-block";
import { HeroBlock } from "./hero-block";
import { IncludedSplitBlock } from "./included-split-block";
import { MapBlock } from "./map-block";
import { OrganizersBlock } from "./organizers-block";
import { PracticalBlock } from "./practical-block";
import { ProseBlock } from "./prose-block";
import { StatsBlock } from "./stats-block";

interface Props {
  block: EventBlock;
  /** Passed through to the hero so it can derive sensible defaults. */
  fallbackTitle: string;
  fallbackCtaHref: string;
  /** Optional status badge — rendered inside hero block only. */
  heroBadge?: React.ReactNode;
  /** Subtle count text („4 z 20 přihlášeno") rendered next to hero CTA.
   *  Předtím žilo jako badge nad titulem, ale visual byl přeplácaný;
   *  přesun k CTA drží layout klidný a informaci k akční zóně. */
  heroCountLabel?: string | null;
  /** Event images — needed by the gallery block (pulls from event.images). */
  images?: EventImage[];
  /** Visual tone for this block — assigned by the page based on position. */
  tone?: BlockTone;
  /** Single source of truth for price/currency/note (event-level).
   *  Included_split block prefers these over its own legacy payload. */
  eventPrice?: {
    amount: string | null;
    currency: string;
    note: string;
  };
  /** Inline gear-list payloads keyed by slug; passed to gear blocks. */
  gearListsBySlug?: Record<string, PublicGearList>;
  /** Inline organizer side-lookup (event.organizers_by_user_id) for the
   *  organizers block — server-side joined User data per user_id. */
  organizersByUserId?: Record<string, OrganizerLookupEntry>;
  /** Když true, hero CTA se schová a místo něj přijde disabled label
   *  (past events, cancelled). Propaguje se přes BlockRenderer do
   *  HeroBlock. */
  heroCtaDisabled?: boolean;
  heroCtaDisabledLabel?: string;
  /** Event location fields — když hero payload má `show_location=true`,
   *  vykreslí systémovou meta dlaždici „Místo" s odkazem na mapu. Data
   *  se nikam neduplikují → single source of truth s formulářem
   *  Nastavení. */
  eventLocationText?: string;
  eventMeetingPointText?: string;
  eventLocationUrl?: string;
  /** Event dates — když hero payload má `show_dates=true`, vykreslí
   *  systémovou meta dlaždici „Termín" s auto-formátovaným rozsahem
   *  a sub-řádkem s časem v cílové time zóně. */
  eventStartsAt?: string;
  eventEndsAt?: string;
  eventTz?: string;
  /** Event.description — hero použije jako fallback subtitle, když
   *  vlastní subtitle v payloadu není. */
  eventDescription?: string;
}

/** Sekce zapsané AI horským průvodcem (id + typ jako na backendu, olaf_mcp/guide.py). */
const GUIDE_BLOCK_TYPES: Record<string, string> = {
  "guide-gear": "prose",
  "guide-risks": "prose",
  "guide-plan": "days",
};

/** Upozornění C5; znění drží shodně s olaf_mcp/guide.py (DISCLAIMER). */
export const GUIDE_DISCLAIMER =
  "Upozornění: AI horský průvodce je pomůcka. Nenahrazuje kvalifikovaného průvodce ani úsudek na místě.";

export function isGuideBlock(block: { id?: string; type: string }): boolean {
  return !!block.id && GUIDE_BLOCK_TYPES[block.id] === block.type;
}

/** Sekce od AI průvodce vždy s upozorněním C5 pod obsahem. */
export function BlockRenderer(props: Props) {
  const rendered = <BlockContent {...props} />;
  if (!isGuideBlock(props.block)) return rendered;
  return (
    <>
      {rendered}
      <div className="mx-auto max-w-5xl px-4 pb-8" data-testid="guide-disclaimer">
        <Alert variant="info">{GUIDE_DISCLAIMER}</Alert>
      </div>
    </>
  );
}

function BlockContent({
  block,
  fallbackTitle,
  fallbackCtaHref,
  heroBadge,
  heroCountLabel,
  images = [],
  tone = "canvas",
  eventPrice,
  gearListsBySlug,
  organizersByUserId,
  heroCtaDisabled,
  heroCtaDisabledLabel,
  eventLocationText,
  eventMeetingPointText,
  eventLocationUrl,
  eventStartsAt,
  eventEndsAt,
  eventTz,
  eventDescription,
}: Props) {
  switch (block.type) {
    case "hero":
      return (
        <HeroBlock
          payload={block.payload}
          fallbackTitle={fallbackTitle}
          fallbackCtaHref={fallbackCtaHref}
          badge={heroBadge}
          countLabel={heroCountLabel}
          tone={tone}
          ctaDisabled={heroCtaDisabled}
          ctaDisabledLabel={heroCtaDisabledLabel}
          eventLocationText={eventLocationText}
          eventMeetingPointText={eventMeetingPointText}
          eventLocationUrl={eventLocationUrl}
          eventStartsAt={eventStartsAt}
          eventEndsAt={eventEndsAt}
          eventTz={eventTz}
          eventDescription={eventDescription}
        />
      );
    case "prose":
      return <ProseBlock payload={block.payload} tone={tone} />;
    case "stats":
      return <StatsBlock payload={block.payload} tone={tone} />;
    case "days":
      return <DaysBlock payload={block.payload} tone={tone} />;
    case "included_split":
      return (
        <IncludedSplitBlock
          payload={block.payload}
          tone={tone}
          eventPrice={eventPrice}
        />
      );
    case "gallery":
      return (
        <GalleryBlock payload={block.payload} images={images} tone={tone} />
      );
    case "map":
      return <MapBlock payload={block.payload} tone={tone} />;
    case "faq":
      return <FaqBlock payload={block.payload} tone={tone} />;
    case "practical":
      return <PracticalBlock payload={block.payload} tone={tone} />;
    case "gear":
      return (
        <GearBlock
          payload={block.payload}
          list={gearListsBySlug?.[block.payload.list_slug]}
          tone={tone}
        />
      );
    case "organizers":
      return (
        <OrganizersBlock
          payload={block.payload}
          lookup={organizersByUserId}
          tone={tone}
        />
      );
    default:
      return null;
  }
}
