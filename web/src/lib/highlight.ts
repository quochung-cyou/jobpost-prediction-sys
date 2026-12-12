import { sectionSlot } from "./format"

const TOKEN_RE = /#(URL|EMAIL|PHONE)_[0-9a-f]{8,}#/g
export const TOKEN_TEXT: Record<string, string> = { URL: "link", EMAIL: "e-mail address", PHONE: "phone number" }
const ENTITY_RE = /&(amp|lt|gt|quot|apos|nbsp|#39|#34);/g
const ENTITY_GLYPH: Record<string, string> = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ", "#39": "'", "#34": '"' }

export interface EvidenceSpan {
  idx: number
  start: number
  end: number
  quote: string
  section?: string | null
}

export interface HintSpan {
  idx: number
  start: number
  end: number
  detail?: string | null
  section?: string | null
}

export type TextPart = { text: string; entity?: undefined } | { text: string; entity: { raw: string; glyph: string } }

export function textParts(s: string): TextPart[] {
  const out: TextPart[] = []
  let last = 0
  for (const m of s.matchAll(ENTITY_RE)) {
    const at = m.index ?? 0
    if (at > last) out.push({ text: s.slice(last, at) })
    out.push({ text: m[0], entity: { raw: m[0], glyph: ENTITY_GLYPH[m[1]] } })
    last = at + m[0].length
  }
  if (last < s.length || !out.length) out.push({ text: s.slice(last) })
  return out
}

export type Segment =
  | { kind: "ev-tag"; idx: number; section: string | null; slot: number }
  | {
      kind: "text"
      text: string
      token: string | null
      hints: { idx: number[]; sections: string[]; first: string | null } | null
      evidence: { idx: number[]; section: string | null; slot: number; overlap: boolean } | null
    }
  | { kind: "hint-tag"; idx: number; section: string | null }

function cpIndexer(text: string, cps: string[]): (i: number) => number {
  if (cps.length === text.length) return (i) => i
  const map = new Int32Array(text.length + 1)
  let u = 0
  cps.forEach((ch, c) => {
    for (let k = 0; k < ch.length; k++) map[u + k] = c
    u += ch.length
  })
  map[text.length] = cps.length
  return (i) => map[i]
}

export function segmentField(
  text: string,
  { evidence = [], hints = [] }: { evidence?: EvidenceSpan[]; hints?: HintSpan[] } = {},
): { segments: Segment[]; mismatched: number[]; placed: number[] } {
  const cps = Array.from(text)
  const n = cps.length
  const slice = (a: number, b: number) => cps.slice(a, b).join("")
  const mismatched: number[] = []
  const okEv: EvidenceSpan[] = []
  for (const e of evidence) {
    if (Number.isInteger(e.start) && Number.isInteger(e.end) && e.start >= 0 && e.end <= n && e.start < e.end && slice(e.start, e.end) === e.quote) okEv.push(e)
    else mismatched.push(e.idx)
  }
  const okHints = hints.filter(
    (s) => Number.isInteger(s.start) && s.start >= 0 && s.end <= n && s.start < s.end && (!s.detail || slice(s.start, s.end) === s.detail),
  )
  const toCp = cpIndexer(text, cps)
  const tokens: { start: number; end: number; kind: string }[] = []
  for (const m of text.matchAll(TOKEN_RE)) tokens.push({ start: toCp(m.index ?? 0), end: toCp((m.index ?? 0) + m[0].length), kind: m[1] })

  const cuts = new Set([0, n])
  for (const s of [...okEv, ...okHints, ...tokens]) {
    cuts.add(s.start)
    cuts.add(s.end)
  }
  const points = [...cuts].sort((a, b) => a - b)
  const segments: Segment[] = []
  for (let k = 0; k < points.length - 1; k++) {
    const a = points[k]
    const b = points[k + 1]
    if (a === b) continue
    const evs = okEv.filter((e) => e.start <= a && e.end >= b)
    const hs = okHints.filter((s) => s.start <= a && s.end >= b)
    const tok = tokens.find((t) => t.start <= a && t.end >= b)
    for (const e of okEv.filter((x) => x.start === a)) {
      segments.push({ kind: "ev-tag", idx: e.idx, section: e.section || null, slot: sectionSlot(e.section) })
    }
    const primary = evs.length ? evs.slice().sort((x, y) => x.start - y.start || x.idx - y.idx)[0] : null
    segments.push({
      kind: "text",
      text: slice(a, b),
      token: tok ? tok.kind : null,
      hints: hs.length ? { idx: hs.map((x) => x.idx), sections: [...new Set(hs.map((x) => x.section || ""))], first: hs[0].section || null } : null,
      evidence: primary
        ? { idx: evs.map((x) => x.idx), section: primary.section || null, slot: sectionSlot(primary.section), overlap: evs.length > 1 }
        : null,
    })
    for (const s of okHints.filter((x) => x.end === b)) {
      if (okEv.some((e) => e.start <= s.start && e.end >= s.end)) continue
      segments.push({ kind: "hint-tag", idx: s.idx, section: s.section || null })
    }
  }
  return { segments, mismatched, placed: okEv.map((e) => e.idx) }
}
