import type { Json } from "./api"

export class YamlError extends Error {
  reason: string
  line: number
  column: number

  constructor(message: string, line: number, column = 1) {
    super(`${message} (line ${line}, column ${column})`)
    this.reason = message
    this.line = line
    this.column = column
  }
}

export class YamlDate {
  text: string

  constructor(text: string) {
    this.text = text
  }
  toString(): string {
    return this.text
  }
}

interface Line {
  no: number
  raw: string
  indent: number
  content: string
}

type Path = Array<string | number>

export interface Parsed {
  value: Json
  lines: Map<string, number>
}

const KEY_RE = /^(?:"((?:[^"\\]|\\.)*)"|'((?:[^']|'')*)'|([^\s#'"\-?:,[\]{}&*!|>%@`][^#]*?|-[^\s#][^#]*?|\?[^\s][^#]*?))\s*:(?:\s+|$)/

export function parse(text: string): Parsed {
  const src = text.replace(/\r\n?/g, "\n").split("\n")
  const lines: Line[] = src.map((raw, i) => {
    const m = /^( *)(.*)$/.exec(raw)!
    if (/^ *\t/.test(raw) && raw.trim()) throw new YamlError("tabs are not allowed for indentation", i + 1, m[1].length + 1)
    return { no: i + 1, raw, indent: m[1].length, content: m[2] }
  })
  const p = new Parser(lines)
  p.skip()
  if (p.i >= lines.length) return { value: null, lines: p.map }
  const first = lines[p.i]
  const value = p.node(first.indent, [])
  p.skip()
  if (p.i < lines.length) {
    const l = lines[p.i]
    throw new YamlError("expected the end of the document, found more content", l.no, l.indent + 1)
  }
  return { value, lines: p.map }
}

function isBlank(line: Line): boolean {
  const c = line.content
  return c === "" || c.startsWith("#")
}

function stripComment(s: string): string {
  const m = /(^|\s)#/.exec(s)
  return (m ? s.slice(0, m.index) : s).trimEnd()
}

class Parser {
  lines: Line[]
  i: number
  map: Map<string, number>

  constructor(lines: Line[]) {
    this.lines = lines
    this.i = 0
    this.map = new Map()
  }

  skip(): void {
    while (this.i < this.lines.length && isBlank(this.lines[this.i])) this.i++
  }

  peek(): Line | null {
    this.skip()
    return this.i < this.lines.length ? this.lines[this.i] : null
  }

  mark(path: Path, line: number): void {
    this.map.set(JSON.stringify(path), line)
  }

  node(indent: number, path: Path): Json {
    const line = this.peek()
    if (!line || line.indent < indent) return null
    if (isSeqItem(line.content)) return this.seq(line.indent, path)
    if (KEY_RE.test(line.content)) return this.mapping(line.indent, path)
    this.i++
    return this.scalar(line.content, line, indent - 1, path)
  }

  mapping(indent: number, path: Path): Record<string, Json> {
    const obj: Record<string, Json> = {}
    for (;;) {
      const line = this.peek()
      if (!line || line.indent < indent) break
      if (line.indent > indent) throw new YamlError("bad indentation of a mapping entry", line.no, line.indent + 1)
      if (isSeqItem(line.content)) throw new YamlError("expected a mapping key, found a sequence item", line.no, line.indent + 1)
      const m = KEY_RE.exec(line.content)
      if (!m) {
        throw new YamlError(
          /:\S/.test(line.content) && !/:\s/.test(line.content)
            ? "expected ': ' after the key (a space is required after the colon)"
            : "could not find the expected ':' of a mapping entry",
          line.no,
          line.indent + 1,
        )
      }
      const key = m[1] !== undefined ? unescapeDouble(m[1], line) : m[2] !== undefined ? m[2].replace(/''/g, "'") : m[3].trim()
      const keyPath = [...path, key]
      this.mark(keyPath, line.no)
      const rest = line.content.slice(m[0].length)
      this.i++
      obj[key] = this.value(rest, line, indent, keyPath, true)
    }
    return obj
  }

  seq(indent: number, path: Path): Json[] {
    const arr: Json[] = []
    for (;;) {
      const line = this.peek()
      if (!line || line.indent < indent) break
      if (line.indent > indent) throw new YamlError("bad indentation of a sequence entry", line.no, line.indent + 1)
      if (!isSeqItem(line.content)) break
      const itemPath = [...path, arr.length]
      this.mark(itemPath, line.no)
      const after = line.content.slice(1)
      const pad = after.length - after.trimStart().length
      const rest = after.trimStart()
      if (!rest || rest.startsWith("#")) {
        this.i++
        arr.push(this.node(indent + 1, itemPath))
      } else if (isSeqItem(rest) || KEY_RE.test(rest)) {
        this.lines[this.i] = { ...line, indent: indent + 1 + pad, content: rest }
        arr.push(this.node(indent + 1 + pad, itemPath))
      } else {
        this.i++
        arr.push(this.value(rest, line, indent, itemPath, false))
      }
    }
    return arr
  }

  value(rest: string, line: Line, parentIndent: number, path: Path, isMapValue: boolean): Json {
    const r = rest.trim()
    if (r === "" || r.startsWith("#")) {
      const next = this.peek()
      if (!next) return null
      if (next.indent > parentIndent) return this.node(next.indent, path)
      if (isMapValue && next.indent === parentIndent && isSeqItem(next.content)) return this.seq(next.indent, path)
      return null
    }
    if (r[0] === "|" || r[0] === ">") return this.block(r, line, parentIndent)
    return this.scalar(r, line, parentIndent, path)
  }

  scalar(r: string, line: Line, parentIndent: number, _path: Path): Json {
    if (r[0] === "[" || r[0] === "{") {
      const fp = new Flow(r, line)
      const v = fp.value()
      fp.ws()
      if (fp.pos < r.length && r[fp.pos] !== "#") throw new YamlError("unexpected text after a flow collection", line.no, line.indent + 1)
      return v
    }
    if (r[0] === '"' || r[0] === "'") return this.quoted(r, line, parentIndent)
    if (r[0] === "&" || r[0] === "*" || r[0] === "!") {
      throw new YamlError("anchors, aliases and tags are not supported in policy packs", line.no, line.indent + 1)
    }
    let text = stripComment(r)
    if (/:\s/.test(text) || text.endsWith(":")) {
      throw new YamlError("mapping values are not allowed here (quote the value if it contains ': ')", line.no, line.indent + 1)
    }
    for (;;) {
      const next = this.lines[this.i]
      if (!next) break
      if (next.content === "") {
        let j = this.i
        while (j < this.lines.length && this.lines[j].content === "") j++
        const after = this.lines[j]
        if (after && after.indent > parentIndent && !after.content.startsWith("#")) {
          text += "\n".repeat(j - this.i)
          this.i = j
          continue
        }
        break
      }
      if (next.indent <= parentIndent || next.content.startsWith("#")) break
      const piece = stripComment(next.content)
      if (/:\s/.test(piece)) throw new YamlError("mapping values are not allowed here", next.no, next.indent + 1)
      text += (text.endsWith("\n") ? "" : " ") + piece
      this.i++
    }
    return resolvePlain(text)
  }

  quoted(r: string, line: Line, _parentIndent: number): string {
    const q = r[0]
    let buf = r.slice(1)
    const startLine = line
    const parts: string[] = []
    for (;;) {
      const end = q === '"' ? findDoubleEnd(buf) : findSingleEnd(buf)
      if (end >= 0) {
        parts.push(buf.slice(0, end))
        const tail = buf.slice(end + 1).trim()
        if (tail && !tail.startsWith("#")) throw new YamlError("unexpected text after a quoted scalar", startLine.no, startLine.indent + 1)
        break
      }
      parts.push(buf)
      const next = this.lines[this.i]
      if (!next) throw new YamlError("found unexpected end of document while scanning a quoted scalar", startLine.no, startLine.indent + 1)
      this.i++
      buf = next.content.trim()
    }
    let out = ""
    parts.forEach((p, k) => {
      const piece = k === 0 ? p.trimEnd() : p.trim()
      if (k === 0) out = piece
      else if (piece === "") out += "\n"
      else out += (out.endsWith("\n") || out === "" ? "" : " ") + piece
    })
    return q === '"' ? unescapeDouble(out, startLine) : out.replace(/''/g, "'")
  }

  block(header: string, line: Line, parentIndent: number): string {
    const m = /^([|>])([+-]?)(\d?)([+-]?)\s*(#.*)?$/.exec(header)
    if (!m) throw new YamlError("invalid block scalar header", line.no, line.indent + 1)
    const folded = m[1] === ">"
    const chomp = m[2] || m[4] || ""
    const raw: string[] = []
    let contentIndent = m[3] ? parentIndent + Number(m[3]) : -1
    while (this.i < this.lines.length) {
      const l = this.lines[this.i]
      if (l.content === "") {
        raw.push("")
        this.i++
        continue
      }
      if (contentIndent < 0) {
        if (l.indent <= parentIndent) break
        contentIndent = l.indent
      }
      if (l.indent < contentIndent) break
      raw.push(l.raw.slice(contentIndent))
      this.i++
    }
    let trailing = 0
    while (raw.length && raw[raw.length - 1] === "") {
      raw.pop()
      trailing++
    }
    let text: string
    if (!folded) text = raw.join("\n")
    else {
      text = ""
      raw.forEach((l, k) => {
        if (k === 0) {
          text = l
          return
        }
        const prev = raw[k - 1]
        if (l === "") text += "\n"
        else if (prev === "" || /^\s/.test(l) || /^\s/.test(prev)) text += (prev === "" ? "" : "\n") + l
        else text += " " + l
      })
    }
    if (chomp === "-") return text
    if (chomp === "+") return text + "\n".repeat(trailing + (raw.length ? 1 : 0))
    return raw.length ? text + "\n" : ""
  }
}

function isSeqItem(content: string): boolean {
  return content === "-" || content.startsWith("- ") || content.startsWith("-\t")
}

function findDoubleEnd(s: string): number {
  for (let i = 0; i < s.length; i++) {
    if (s[i] === "\\") {
      i++
      continue
    }
    if (s[i] === '"') return i
  }
  return -1
}

function findSingleEnd(s: string): number {
  for (let i = 0; i < s.length; i++) {
    if (s[i] === "'") {
      if (s[i + 1] === "'") {
        i++
        continue
      }
      return i
    }
  }
  return -1
}

const ESC: Record<string, string> = { "0": "\0", a: "\x07", b: "\b", t: "\t", "\t": "\t", n: "\n", v: "\v", f: "\f", r: "\r", e: "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\", N: "\x85", _: "\xa0", L: "\u2028", P: "\u2029" }

function unescapeDouble(s: string, line: Line): string {
  return s.replace(/\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|.)/g, (_all, e: string) => {
    if (e.length > 1) return String.fromCodePoint(parseInt(e.slice(1), 16))
    if (e in ESC) return ESC[e]
    throw new YamlError(`found unknown escape character '\\${e}' in a double-quoted scalar`, line.no, line.indent + 1)
  })
}

function resolvePlain(s: string): Json {
  if (s === "" || s === "~" || /^(null|Null|NULL)$/.test(s)) return null
  if (/^(true|True|TRUE|yes|Yes|YES|on|On|ON)$/.test(s)) return true
  if (/^(false|False|FALSE|no|No|NO|off|Off|OFF)$/.test(s)) return false
  if (/^[-+]?(0|[1-9][0-9_]*)$/.test(s)) return Number(s.replace(/_/g, ""))
  if (/^[-+]?([0-9][0-9_]*)?\.[0-9_]*([eE][-+][0-9]+)?$/.test(s) && /\d/.test(s)) return Number(s.replace(/_/g, ""))
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return new YamlDate(s)
  return s
}

class Flow {
  s: string
  pos: number
  line: Line

  constructor(s: string, line: Line) {
    this.s = s
    this.pos = 0
    this.line = line
  }
  err(msg: string): YamlError {
    return new YamlError(msg, this.line.no, this.line.indent + this.pos + 1)
  }
  ws(): void {
    while (this.pos < this.s.length && /\s/.test(this.s[this.pos])) this.pos++
  }
  value(): Json {
    this.ws()
    const c = this.s[this.pos]
    if (c === "[") return this.list()
    if (c === "{") return this.dict()
    if (c === '"' || c === "'") return this.quoted()
    const m = /^[^,\]}:]*(?::(?!\s)[^,\]}:]*)*/.exec(this.s.slice(this.pos))!
    const raw = m[0]
    this.pos += raw.length
    return resolvePlain(raw.trim())
  }
  quoted(): string {
    const q = this.s[this.pos]
    const rest = this.s.slice(this.pos + 1)
    const end = q === '"' ? findDoubleEnd(rest) : findSingleEnd(rest)
    if (end < 0) throw this.err("unterminated quoted scalar in a flow collection (multi-line flow is not supported)")
    this.pos += end + 2
    const body = rest.slice(0, end)
    return q === '"' ? unescapeDouble(body, this.line) : body.replace(/''/g, "'")
  }
  list(): Json[] {
    const out: Json[] = []
    this.pos++
    for (;;) {
      this.ws()
      if (this.pos >= this.s.length) throw this.err("expected ']' to close a flow sequence (multi-line flow is not supported)")
      if (this.s[this.pos] === "]") {
        this.pos++
        return out
      }
      out.push(this.value())
      this.ws()
      if (this.s[this.pos] === ",") this.pos++
      else if (this.s[this.pos] !== "]") throw this.err("expected ',' or ']' in a flow sequence")
    }
  }
  dict(): Record<string, Json> {
    const out: Record<string, Json> = {}
    this.pos++
    for (;;) {
      this.ws()
      if (this.pos >= this.s.length) throw this.err("expected '}' to close a flow mapping (multi-line flow is not supported)")
      if (this.s[this.pos] === "}") {
        this.pos++
        return out
      }
      const key = this.value()
      this.ws()
      if (this.s[this.pos] !== ":") throw this.err("expected ':' in a flow mapping")
      this.pos++
      out[String(key)] = this.value()
      this.ws()
      if (this.s[this.pos] === ",") this.pos++
      else if (this.s[this.pos] !== "}") throw this.err("expected ',' or '}' in a flow mapping")
    }
  }
}

export function locate(parsed: Parsed | null | undefined, loc: Json): number | null {
  if (!parsed || !Array.isArray(loc)) return null
  let path: Path = loc.map((p: Json) => (typeof p === "string" && /^\d+$/.test(p) ? Number(p) : p))
  while (path.length && ["body", "policy", "yaml"].includes(path[0] as string) && !parsed.lines.has(JSON.stringify(path.slice(0, 1)))) {
    path = path.slice(1)
  }
  for (let k = path.length; k > 0; k--) {
    const line = parsed.lines.get(JSON.stringify(path.slice(0, k)))
    if (line) return line
  }
  return null
}

const POLICY_ORDER = ["policy_id", "version", "parent_version", "title", "status", "created_at", "published_at", "changelog", "decision", "sections", "edge_cases"]
const SECTION_ORDER = ["id", "title", "text", "alone", "hints", "field_hints"]

function needsQuotes(s: string): boolean {
  return (
    s === "" ||
    s !== s.trim() ||
    /^[-?:,[\]{}#&*!|>'"%@`]/.test(s) ||
    /: |:$| #|\n|\t/.test(s) ||
    /^(true|false|yes|no|on|off|null|~)$/i.test(s) ||
    /^[-+]?(\d[\d_]*)?(\.\d*)?([eE][-+]?\d+)?$/.test(s) ||
    /^\d{4}-\d{2}-\d{2}/.test(s)
  )
}

function scalar(v: Json): string {
  if (v === null || v === undefined) return "null"
  if (typeof v === "boolean" || typeof v === "number") return String(v)
  const s = String(v)
  return needsQuotes(s) ? JSON.stringify(s) : s
}

function singleQuoted(s: Json): string {
  return `'${String(s).replace(/'/g, "''")}'`
}

function folded(s: string, indent: number, width = 96): string {
  if (s.length + indent < width || /\n|  |^\s|\s$/.test(s)) return scalar(s)
  const words = s.split(" ")
  const lines: string[] = []
  let cur = ""
  for (const w of words) {
    if (cur && cur.length + 1 + w.length > width - indent) {
      lines.push(cur)
      cur = w
    } else cur = cur ? `${cur} ${w}` : w
  }
  if (cur) lines.push(cur)
  const pad = " ".repeat(indent + 2)
  return ">-\n" + lines.map((l) => pad + l).join("\n")
}

function orderedKeys(obj: Record<string, Json>, order: string[]): string[] {
  return [...order.filter((k) => k in obj), ...Object.keys(obj).filter((k) => !order.includes(k))]
}

export function dumpPolicy(policy: Json): string {
  const out: string[] = []
  for (const key of orderedKeys(policy, POLICY_ORDER)) {
    const v = policy[key]
    if (["rendered", "yaml", "content_hash"].includes(key)) continue
    if (key === "sections") {
      out.push("sections:")
      for (const s of v || []) {
        let first = true
        for (const sk of orderedKeys(s, SECTION_ORDER)) {
          const sv = s[sk]
          const lead = first ? "  - " : "    "
          first = false
          if (sk === "hints") {
            if (!sv || !sv.length) {
              out.push(`${lead}hints: []`)
              continue
            }
            out.push(`${lead}hints:`)
            for (const pat of sv) out.push(`      - ${singleQuoted(pat)}`)
          } else if (sk === "field_hints") {
            if (!sv || !sv.length) {
              out.push(`${lead}field_hints: []`)
              continue
            }
            out.push(`${lead}field_hints:`)
            for (const fh of sv) {
              const parts = Object.entries(fh as Record<string, Json>)
                .filter(([, x]) => x !== null && x !== undefined)
                .map(([k, x]) => `${k}: ${scalar(x)}`)
              out.push(`      - {${parts.join(", ")}}`)
            }
          } else if (sk === "text") {
            out.push(`${lead}text: ${folded(sv ?? "", 4)}`)
          } else {
            out.push(`${lead}${sk}: ${scalar(sv)}`)
          }
        }
        out.push("")
      }
    } else if (key === "edge_cases") {
      if (!v || !v.length) out.push("edge_cases: []")
      else {
        out.push("edge_cases:")
        for (const e of v) out.push(`  - ${scalar(e)}`)
      }
    } else if (key === "decision") {
      out.push(`decision: ${folded(v ?? "", 0)}`)
      out.push("")
    } else {
      out.push(`${key}: ${scalar(v)}`)
    }
  }
  return out.join("\n").replace(/\n{3,}/g, "\n\n").trimEnd() + "\n"
}
