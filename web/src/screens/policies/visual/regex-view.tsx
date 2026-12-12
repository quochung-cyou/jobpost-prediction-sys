import * as React from "react"
import { cn } from "@/lib/utils"

type Node =
  | { t: "lit"; s: string }
  | { t: "alt"; options: Node[][] }
  | { t: "class"; src: string; negated: boolean; chars: string }
  | { t: "esc"; c: string }
  | { t: "any" }
  | { t: "anchor"; c: string }
  | { t: "rep"; node: Node; min: number; max: number | null }

class Parser {
  i = 0
  readonly s: string
  constructor(s: string) {
    this.s = s
  }

  alternation(): Node[][] {
    const options: Node[][] = [this.sequence()]
    while (this.s[this.i] === "|") {
      this.i++
      options.push(this.sequence())
    }
    return options
  }

  sequence(): Node[] {
    const out: Node[] = []
    while (this.i < this.s.length && this.s[this.i] !== "|" && this.s[this.i] !== ")") {
      let atom = this.atom()
      atom = this.quantified(atom)
      const last = out[out.length - 1]
      const space = (atom.t === "rep" && atom.node.t === "esc" && atom.node.c === "s") || (atom.t === "esc" && atom.c === "s")
      const dash = atom.t === "class" && !atom.negated && (atom.chars === "- " || atom.chars === " -")
      if (atom.t === "rep" && atom.min === 0 && atom.max === 1 && last?.t === "lit") {
        const n = atom.node
        if (n.t === "lit" && n.s.length === 1 && /\w/.test(n.s)) {
          last.s += `(${n.s})`
          continue
        }
        if ((n.t === "class" && !n.negated && /^(- | -|-)$/.test(n.chars)) || (n.t === "esc" && n.c === "s")) {
          last.s += n.t === "esc" ? " " : "(-)"
          continue
        }
      }
      if ((space || dash) && last?.t === "lit") {
        last.s += dash ? "-" : " "
        continue
      }
      if (atom.t === "lit" && last?.t === "lit") last.s += atom.s
      else out.push(atom)
    }
    return out
  }

  atom(): Node {
    const c = this.s[this.i++]
    if (c === "(") {
      if (this.s[this.i] === "?") {
        const m = /^\?(?::|P?<\w+>|i:)/.exec(this.s.slice(this.i))
        this.i += m ? m[0].length : 1
      }
      const options = this.alternation()
      if (this.s[this.i] === ")") this.i++
      return { t: "alt", options }
    }
    if (c === "[") {
      const start = this.i - 1
      let j = this.i
      if (this.s[j] === "^") j++
      if (this.s[j] === "]") j++
      while (j < this.s.length && this.s[j] !== "]") j += this.s[j] === "\\" ? 2 : 1
      this.i = j + 1
      const src = this.s.slice(start, this.i)
      const negated = src[1] === "^"
      return { t: "class", src, negated, chars: src.slice(negated ? 2 : 1, -1) }
    }
    if (c === "\\") {
      const n = this.s[this.i++] ?? ""
      if (/[bB]/.test(n)) return { t: "anchor", c: `\\${n}` }
      if (/[sSwWdD]/.test(n)) return { t: "esc", c: n }
      return { t: "lit", s: n }
    }
    if (c === ".") return { t: "any" }
    if (c === "^" || c === "$") return { t: "anchor", c }
    return { t: "lit", s: c }
  }

  quantified(atom: Node): Node {
    const c = this.s[this.i]
    let min = -1
    let max: number | null = null
    if (c === "?") [min, max] = [0, 1]
    else if (c === "*") [min, max] = [0, null]
    else if (c === "+") [min, max] = [1, null]
    else if (c === "{") {
      const m = /^\{(\d*),?(\d*)\}/.exec(this.s.slice(this.i))
      if (m) {
        min = Number(m[1] || 0)
        max = m[0].includes(",") ? (m[2] ? Number(m[2]) : null) : min
        this.i += m[0].length - 1
      }
    }
    if (min < 0) return atom
    this.i++
    if (this.s[this.i] === "?") this.i++
    return { t: "rep", node: atom, min, max }
  }
}

function parse(pattern: string): Node[][] | null {
  try {
    const p = new Parser(pattern)
    const out = p.alternation()
    return p.i >= pattern.length ? out : null
  } catch {
    return null
  }
}

const CLASS_TEXT: Record<string, string> = { s: "space", S: "non-space", w: "letter", W: "non-letter", d: "digit", D: "non-digit" }

function classText(n: Extract<Node, { t: "class" }>): string {
  if (n.negated && /^\.!\?\\n$|^\.!\?\\n\\r$/.test(n.chars)) return "same sentence"
  const chars = n.chars.replace(/\\(.)/g, "$1")
  if (!n.negated && /^\d-\d$/.test(chars)) return `a digit ${chars}`
  if (!n.negated && chars.length <= 6 && !chars.includes("-")) return `one of ${chars.split("").join(" ")}`
  return n.negated ? `not ${chars}` : n.src
}

function Chip({ children, tone = "plain", title }: { children: React.ReactNode; tone?: "plain" | "gap" | "meta"; title?: string }) {
  return (
    <span
      title={title}
      className={cn(
        "inline-flex h-6 items-center rounded px-1.5 text-[12px] leading-none whitespace-nowrap",
        tone === "plain" && "bg-hint/12 font-medium text-foreground ring-1 ring-hint/25",
        tone === "gap" && "border border-dashed border-muted-foreground/40 text-[11px] text-muted-foreground",
        tone === "meta" && "bg-muted text-[11px] text-muted-foreground",
      )}
    >
      {children}
    </span>
  )
}

function rangeText(min: number, max: number | null): string {
  if (max === null) return min === 0 ? "any length" : `${min}+`
  if (min === max) return `exactly ${min}`
  return min === 0 ? `up to ${max}` : `${min}–${max}`
}

function Seq({ nodes, depth }: { nodes: Node[]; depth: number }) {
  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      {nodes.map((n, i) => (
        <One key={i} node={n} depth={depth} />
      ))}
    </span>
  )
}

function Choices({ options, depth }: { options: Node[][]; depth: number }) {
  if (options.length === 1) return <Seq nodes={options[0]} depth={depth + 1} />
  const word = (o: Node[]): string | null => {
    if (o.length === 1 && o[0].t === "lit") return o[0].s.trim()
    const [a, b] = o
    if (o.length === 2 && a.t === "lit" && b.t === "rep" && b.min === 0 && b.max === 1 && b.node.t === "lit" && b.node.s.length === 1) return `${a.s.trim()}(${b.node.s})`
    return null
  }
  const words = options.map(word)
  if (words.every((w) => w !== null) && options.length <= 16) {
    return (
      <span className="inline-flex flex-wrap items-center gap-0.5 rounded-md border border-hint/30 bg-background px-1 py-0.5" title="any one of these">
        {words.map((w, i) => (
          <React.Fragment key={i}>
            {i ? <span className="px-0.5 text-[10px] text-muted-foreground">or</span> : null}
            <Chip>{w}</Chip>
          </React.Fragment>
        ))}
      </span>
    )
  }
  return (
    <span className="inline-grid gap-1 rounded-md border border-hint/30 bg-background p-1" title="any one of these">
      {options.map((o, i) => (
        <span key={i} className="flex items-center gap-1">
          <span className="w-4 shrink-0 text-right text-[10px] text-muted-foreground">{i ? "or" : ""}</span>
          <Seq nodes={o} depth={depth + 1} />
        </span>
      ))}
    </span>
  )
}

function One({ node, depth }: { node: Node; depth: number }) {
  switch (node.t) {
    case "lit": {
      const s = node.s
      if (!s.trim()) return null
      return <Chip>{s.trim()}</Chip>
    }
    case "alt":
      return <Choices options={node.options} depth={depth} />
    case "anchor":
      return null
    case "any":
      return <Chip tone="meta">any character</Chip>
    case "esc":
      return node.c === "s" ? null : <Chip tone="meta">{CLASS_TEXT[node.c]}</Chip>
    case "class":
      return <Chip tone="meta">{classText(node)}</Chip>
    case "rep": {
      const inner = node.node
      if (inner.t === "esc" && inner.c === "s") return null
      if (inner.t === "esc" && inner.c === "w" && node.max === null) return <Chip tone="meta" title="\\w*">…any ending</Chip>
      if (inner.t === "class" && inner.negated && classText(inner) === "same sentence") {
        return (
          <Chip tone="gap" title={`${inner.src}{${node.min},${node.max ?? ""}}`}>
            ↔ {rangeText(node.min, node.max)} characters, same sentence
          </Chip>
        )
      }
      if (inner.t === "any" || inner.t === "class") {
        return (
          <Chip tone="gap">
            {inner.t === "any" ? "anything" : classText(inner)}, {rangeText(node.min, node.max)}
          </Chip>
        )
      }
      if (node.min === 0 && node.max === 1) {
        if (inner.t === "lit" && inner.s.length === 1 && /\w/.test(inner.s)) return <span className="-ml-1 text-[12px] font-medium text-muted-foreground">({inner.s})</span>
        return (
          <span className="inline-flex items-center gap-1 rounded-md border border-dashed border-muted-foreground/40 px-1 py-0.5" title="optional">
            <span className="text-[10px] text-muted-foreground">optional</span>
            <One node={inner} depth={depth + 1} />
          </span>
        )
      }
      return (
        <span className="inline-flex items-center gap-1">
          <One node={inner} depth={depth + 1} />
          <span className="text-[10px] text-muted-foreground">×{rangeText(node.min, node.max)}</span>
        </span>
      )
    }
  }
}

export function patternWords(pattern: string): string[] {
  const tree = parse(pattern)
  if (!tree) return []
  const out: string[] = []
  const walk = (n: Node) => {
    if (n.t === "lit" && n.s.trim().length > 1) out.push(n.s.trim())
    else if (n.t === "alt") n.options.forEach((o) => o.forEach(walk))
    else if (n.t === "rep") walk(n.node)
  }
  tree.forEach((seq) => seq.forEach(walk))
  return [...new Set(out)]
}

export function RegexView({ pattern, className }: { pattern: string; className?: string }) {
  const tree = React.useMemo(() => parse(pattern), [pattern])
  if (!tree) return <code className={cn("font-mono text-xs break-all", className)}>{pattern}</code>
  return (
    <div data-slot="regex-view" className={cn("grid gap-1.5", className)}>
      {tree.map((seq, i) => (
        <div key={i} className="flex items-start gap-1.5">
          {tree.length > 1 ? <span className="mt-1 w-10 shrink-0 text-[10px] font-medium text-muted-foreground uppercase">{i ? "or" : "either"}</span> : null}
          <Seq nodes={seq} depth={0} />
        </div>
      ))}
    </div>
  )
}
