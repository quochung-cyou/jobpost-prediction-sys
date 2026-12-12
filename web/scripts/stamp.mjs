import { createHash } from "node:crypto"
import { readdirSync, readFileSync, statSync, writeFileSync } from "node:fs"
import { join, relative, sep } from "node:path"
import { fileURLToPath } from "node:url"

const WEB = fileURLToPath(new URL("..", import.meta.url))
const OUT = join(WEB, "..", "src", "labeler", "ui", "static", "build.json")

export function sourceFiles(dir = WEB) {
  const out = []
  for (const name of readdirSync(dir)) {
    if (name.startsWith(".")) continue
    const full = join(dir, name)
    const rel = relative(WEB, full).split(sep).join("/")
    if (rel === "node_modules" || rel === "README.md") continue
    if (statSync(full).isDirectory()) out.push(...sourceFiles(full))
    else out.push(rel)
  }
  return out
}

export function sourceHash() {
  const files = sourceFiles().sort()
  const h = createHash("sha256")
  for (const rel of files) {
    const digest = createHash("sha256").update(readFileSync(join(WEB, rel))).digest("hex")
    h.update(`${rel}\0${digest}\n`)
  }
  return { sha256: h.digest("hex"), files: files.length }
}

const { sha256, files } = sourceHash()
writeFileSync(OUT, `${JSON.stringify({ source_sha256: sha256, source_files: files, hash: "sha256 of '<path>\\0<sha256>\\n' per file under web/ (no node_modules, dot-files, README.md), sorted by path" }, null, 2)}\n`)
console.log(`build.json: ${sha256} over ${files} files`)
