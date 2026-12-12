export type TokenKind = "key" | "punct" | "text" | "string" | "literal" | "comment" | "section" | "verdict" | "pattern" | "space"

export interface Token {
  kind: TokenKind
  text: string
}

const LITERAL = /^(null|~|true|false|yes|no|on|off|-?\d+(\.\d+)?|\d{4}-\d{2}-\d{2})$/i
const VERDICT = /^(VIOLATING|ALLOWED|NEEDS_REVIEW)$/
const KEY = /^((?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s#'"\-?:,[\]{}][^#]*?|-[^\s#][^#]*?))(\s*:)(?=\s|$)/
const BLOCK = /^[|>][-+]?\d*\s*(#.*)?$/

function prose(text: string, kind: TokenKind, out: Token[]): void {
  const re = /§\d+/g
  let at = 0
  for (const m of text.matchAll(re)) {
    if (m.index! > at) out.push({ kind, text: text.slice(at, m.index) })
    out.push({ kind: "section", text: m[0] })
    at = m.index! + m[0].length
  }
  if (at < text.length) out.push({ kind, text: text.slice(at) })
}

function commentAt(s: string): number {
  let quote: string | null = null
  for (let i = 0; i < s.length; i++) {
    const c = s[i]
    if (quote) {
      if (c === quote) quote = null
    } else if (c === "'" || c === '"') {
      if (i === 0 || /\s|[[{,:]/.test(s[i - 1])) quote = c
    } else if (c === "#" && (i === 0 || /\s/.test(s[i - 1]))) return i
  }
  return -1
}

function flow(s: string, out: Token[]): void {
  for (const part of s.split(/([[\]{},:])/)) {
    if (!part) continue
    if (/^[[\]{},:]$/.test(part)) out.push({ kind: "punct", text: part })
    else {
      const lead = /^\s*/.exec(part)![0]
      const body = part.trim()
      const tail = part.slice(lead.length + body.length)
      if (lead) out.push({ kind: "space", text: lead })
      if (body) scalar(body, "text", out)
      if (tail) out.push({ kind: "space", text: tail })
    }
  }
}

function scalar(v: string, plain: TokenKind, out: Token[]): void {
  if (!v) return
  if (v[0] === "'" || v[0] === '"') prose(v, "string", out)
  else if (v[0] === "[" || v[0] === "{") flow(v, out)
  else if (VERDICT.test(v)) out.push({ kind: "verdict", text: v })
  else if (LITERAL.test(v)) out.push({ kind: "literal", text: v })
  else if (/^§\d+$/.test(v)) out.push({ kind: "section", text: v })
  else prose(v, plain, out)
}

interface Open {
  key: string
  indent: number
}

export function tokenize(text: string): Token[][] {
  const lines = text.split("\n")
  const out: Token[][] = []
  const keys: Open[] = []
  let block: number | null = null
  let cont: { indent: number; kind: TokenKind } | null = null
  for (const raw of lines) {
    const toks: Token[] = []
    const indent = /^ */.exec(raw)![0].length
    const body = raw.slice(indent)
    if (!body.trim()) {
      if (raw) toks.push({ kind: "space", text: raw })
      out.push(toks)
      continue
    }
    if (indent) toks.push({ kind: "space", text: raw.slice(0, indent) })
    if (block !== null && indent > block) {
      prose(body, "text", toks)
      out.push(toks)
      continue
    }
    block = null
    if (cont && indent > cont.indent && !body.startsWith("#")) {
      prose(body, cont.kind, toks)
      out.push(toks)
      continue
    }
    cont = null
    if (body.startsWith("#")) {
      toks.push({ kind: "comment", text: body })
      out.push(toks)
      continue
    }
    let rest = body
    let col = indent
    let dash = indent
    while (/^-(\s|$)/.test(rest)) {
      const m = /^-\s*/.exec(rest)!
      toks.push({ kind: "punct", text: "-" })
      if (m[0].length > 1) toks.push({ kind: "space", text: m[0].slice(1) })
      dash = col
      col += m[0].length
      rest = rest.slice(m[0].length)
      while (keys.length && keys[keys.length - 1].indent > indent) keys.pop()
    }
    const inSeq = col > indent
    const parent = keys.length ? keys[keys.length - 1].key : ""
    const c = commentAt(rest)
    const comment = c >= 0 ? rest.slice(c) : ""
    let value = c >= 0 ? rest.slice(0, c) : rest
    const trail = /\s*$/.exec(value)![0]
    value = value.slice(0, value.length - trail.length)
    const k = KEY.exec(value)
    let valueIndent = dash
    if (k) {
      while (keys.length && keys[keys.length - 1].indent >= col) keys.pop()
      toks.push({ kind: "key", text: k[1] })
      toks.push({ kind: "punct", text: k[2].trim() })
      const v = value.slice(k[0].length)
      const lead = /^\s*/.exec(v)![0]
      if (lead) toks.push({ kind: "space", text: lead })
      value = v.slice(lead.length)
      const name = k[1].replace(/^['"]|['"]$/g, "")
      if (!value) keys.push({ key: name, indent: col })
      else if (BLOCK.test(value)) {
        toks.push({ kind: "punct", text: value })
        block = col
        value = ""
      }
      valueIndent = col
    }
    if (value) {
      const kind: TokenKind = inSeq && !k && parent === "hints" ? "pattern" : "text"
      scalar(value, kind, toks)
      if (value[0] !== "[" && value[0] !== "{") cont = { indent: valueIndent, kind: value[0] === "'" || value[0] === '"' ? "string" : kind }
    }
    if (trail) toks.push({ kind: "space", text: trail })
    if (comment) toks.push({ kind: "comment", text: comment })
    out.push(toks)
  }
  return out
}
