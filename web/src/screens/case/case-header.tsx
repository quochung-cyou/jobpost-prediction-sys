import { ArrowLeft, ArrowRight, Check, ChevronLeft, ChevronRight } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Kbd } from "@/components/ui/kbd"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { FieldText } from "@/components/app/field-text"
import { ConfidenceMeter, DeciderBadge, RiskMeter } from "@/components/app/meters"
import { InjectionPill } from "@/components/app/pills"
import { SectionList } from "@/components/app/section-chip"
import { VerdictBadge } from "@/components/app/verdict-badge"
import type { Json } from "@/lib/api"
import { absTime, LABEL_TEXT, relTime, shortDate } from "@/lib/format"
import { sectionTitles } from "@/lib/policy"
import { state } from "@/lib/store"
import { cn } from "@/lib/utils"
import { companyOf, fieldSpans, type CaseModel } from "./case-model"

export interface CaseNav {
  index: number | null
  total: number
  more: boolean
  prev: string | null
  next: string | null
  queueHref: string
}

function Fact({ term, children, className }: { term: string; children: React.ReactNode; className?: string }) {
  return (
    <div className={cn("grid gap-0.5", className)}>
      <dt className="text-[11px] text-muted-foreground">{term}</dt>
      <dd className="flex h-5 items-center">{children}</dd>
    </div>
  )
}

function NavButton({ href, label, keyName, children }: { href: string | null; label: string; keyName: string; children: React.ReactNode }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        {href ? (
          <Button variant="ghost" size="icon-xs" asChild aria-keyshortcuts={keyName}>
            <a href={href} aria-label={label}>
              {children}
            </a>
          </Button>
        ) : (
          <Button variant="ghost" size="icon-xs" disabled aria-label={label}>
            {children}
          </Button>
        )}
      </TooltipTrigger>
      <TooltipContent>
        {label} <Kbd>{keyName}</Kbd>
      </TooltipContent>
    </Tooltip>
  )
}

export function CaseHeader({ model, policy, nav, showHints }: { model: CaseModel; policy: Json; nav: CaseNav; showHints: boolean }) {
  const { detail, posting, result } = model
  const review: Json = detail.review
  const company = companyOf(posting)
  const title = String(posting.title ?? "")
  const { evidence, hints } = fieldSpans(model, "title")
  const titles = sectionTitles(policy)
  const old = result && state.activeVersion && result.policy_version !== state.activeVersion
  return (
    <header data-slot="case-head" className="border-b px-6 pt-3 pb-4 lg:px-8">
      <div className="flex items-center gap-2 text-xs text-muted-foreground">
        <a href={nav.queueHref} className="-ml-1 inline-flex items-center gap-1 rounded-sm px-1 py-0.5 hover:bg-accent hover:text-foreground">
          <ArrowLeft className="size-3.5" aria-hidden="true" />
          Queue
          <Kbd className="ml-0.5 h-4 text-[10px]">Esc</Kbd>
        </a>
        <span aria-hidden="true">/</span>
        <span className="font-mono text-foreground tnum">Case #{detail.job_id || model.jobId}</span>
        {detail.received_at ? <span title={absTime(detail.received_at)}>· received {shortDate(detail.received_at)}</span> : null}
        {result?.labeled_at ? <span title={absTime(result.labeled_at)}>· labeled {relTime(result.labeled_at)}</span> : null}
        <div className="ml-auto flex items-center gap-1">
          <span data-slot="case-position" className="mr-1 tnum">
            {nav.index === null ? "Not in the current queue" : `${nav.index + 1} of ${nav.total}${nav.more ? "+" : ""} in the queue`}
          </span>
          <NavButton href={nav.prev} label="Previous case" keyName="k">
            <ChevronLeft />
          </NavButton>
          <NavButton href={nav.next} label="Next case" keyName="j">
            <ChevronRight />
          </NavButton>
        </div>
      </div>

      <div className="mt-2 flex flex-wrap items-start justify-between gap-x-8 gap-y-3">
        <div className="min-w-0 flex-[1_1_22rem]">
          <h1 data-field={title.trim() ? "title" : undefined} className="text-xl leading-snug font-semibold tracking-tight text-balance break-words">
            {title.trim() ? <FieldText text={title} evidence={evidence} hints={hints} showHints={showHints} /> : <span className="text-muted-foreground italic">(untitled)</span>}
          </h1>
          <p className="mt-1 flex flex-wrap items-center gap-x-1.5 text-sm text-muted-foreground">
            {company ? <span className="max-w-[28rem] truncate">{company}</span> : <span className="italic">no company named</span>}
            {posting.location ? (
              <>
                <span aria-hidden="true">·</span>
                <span>{posting.location}</span>
              </>
            ) : null}
            {posting.telecommuting === true ? (
              <>
                <span aria-hidden="true">·</span>
                <span>Remote</span>
              </>
            ) : null}
          </p>
        </div>

        {result ? (
          <div data-slot="case-verdict" className="flex shrink-0 flex-col items-start gap-2 lg:items-end">
            <div className="flex flex-wrap items-center gap-2">
              {result.injection_flags?.length ? <InjectionPill /> : null}
              <span className="text-xs text-muted-foreground">Agent</span>
              <VerdictBadge label={result.label} size="lg" />
              {review?.outcome === "overturned" ? (
                <>
                  <ArrowRight className="size-4 text-muted-foreground" aria-hidden="true" />
                  <span className="text-xs text-muted-foreground">Analyst</span>
                  <VerdictBadge label={review.decision} size="lg" title={`Overturned to ${LABEL_TEXT[review.decision]} by ${review.reviewer}, ${absTime(review.created_at)}`} />
                </>
              ) : review?.outcome === "confirmed" ? (
                <span className="inline-flex items-center gap-1 text-xs font-medium text-ok" title={`Confirmed by ${review.reviewer}, ${absTime(review.created_at)}`}>
                  <Check className="size-3.5" aria-hidden="true" />
                  Confirmed
                </span>
              ) : null}
            </div>
            <dl className="flex flex-wrap items-start gap-x-5 gap-y-1">
              <Fact term="Confidence">
                <ConfidenceMeter value={result.confidence} />
              </Fact>
              <Fact term="Tier-0 risk">
                <RiskMeter value={result.risk_score} />
              </Fact>
              <Fact term="Decided by" className="max-w-[13rem]">
                <DeciderBadge decidedBy={result.decided_by} />
              </Fact>
              <Fact term="Policy">
                <a
                  href={`#/policies/${encodeURIComponent(result.policy_version)}`}
                  data-slot="version"
                  data-old={old ? "true" : undefined}
                  title={old ? `Labeled under ${result.policy_version}; ${state.activeVersion} is active` : "The active policy"}
                  className={cn("font-mono text-xs tnum hover:underline", old ? "rounded-sm bg-review-soft px-1 font-semibold text-review" : "text-foreground")}
                >
                  {result.policy_version}
                </a>
              </Fact>
              <Fact term="Cites">
                <SectionList ids={result.policy_sections} titles={titles} />
              </Fact>
            </dl>
          </div>
        ) : (
          <div data-slot="case-verdict" className="flex shrink-0 items-center gap-2">
            <VerdictBadge label={null} size="lg" text={detail.status === "failed" ? "Failed" : detail.status === "labeled" ? "Label outdated" : "Not labeled yet"} />
          </div>
        )}
      </div>
    </header>
  )
}
