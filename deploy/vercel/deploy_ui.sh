#!/usr/bin/env bash
set -euo pipefail

ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
NODE_BIN="${NODE_BIN:-$HOME/tools/node-v24.22.2-linux-x64/bin}"
VERCEL="${VERCEL_BIN:-$HOME/tools/vercel-cli/bin/vercel}"
TOKEN_FILE="${VERCEL_TOKEN_FILE:-$HOME/.config/vercel/alice-token}"
PROJECT="${VERCEL_PROJECT:-alice-analyst-ui}"
STAGE_ROOT="${VERCEL_STAGE:-${XDG_CACHE_HOME:-$HOME/.cache}/alice-labeling-vercel}/$PROJECT"

REV=HEAD
DOCS_REV=""
CHECK=0
while [ $# -gt 0 ]; do
  case "$1" in
    --rev) REV="$2"; shift 2 ;;
    --docs-rev) DOCS_REV="$2"; shift 2 ;;
    --check) CHECK=1; shift ;;
    *) echo "deploy_ui: unknown argument: $1" >&2; exit 2 ;;
  esac
done

fail() { echo "deploy_ui: $*" >&2; exit 1; }
export PATH="$NODE_BIN:$PATH"
[ -x "$NODE_BIN/node" ] || fail "node not found at $NODE_BIN"
[ -x "$VERCEL" ] || fail "Vercel CLI not found at $VERCEL"
[ -r "$TOKEN_FILE" ] || fail "token file $TOKEN_FILE is not readable"
[ "$(stat -c %a "$TOKEN_FILE")" = 600 ] || fail "token file $TOKEN_FILE must be mode 600"
SHA="$(git -C "$ROOT" rev-parse --short=7 "$REV^{commit}")"
git -C "$ROOT" cat-file -e "$SHA:src/labeler/ui/static/index.html" 2>/dev/null || fail "no UI at $SHA"
DOCS_SHA="$SHA"
[ -n "$DOCS_REV" ] && DOCS_SHA="$(git -C "$ROOT" rev-parse --short=7 "$DOCS_REV^{commit}")"
ARCH=docs/design/architecture
HAS_ARCH=0
git -C "$ROOT" cat-file -e "$DOCS_SHA:$ARCH" 2>/dev/null && HAS_ARCH=1
[ -n "$DOCS_REV" ] && [ "$HAS_ARCH" = 0 ] && fail "no $ARCH at $DOCS_SHA"
if [ "$CHECK" = 1 ]; then
  echo "ok: node $(node --version), vercel $("$VERCEL" --version 2>/dev/null | tail -1), UI at $SHA, diagrams $([ "$HAS_ARCH" = 1 ] && echo "at $DOCS_SHA" || echo none), project $PROJECT"
  exit 0
fi

architecture_index() {
  local dir="$1" rev="$2" name title f names=()
  for name in c4-container c4-context c4-posting-flow c4-cascade cascade policy-change; do
    [ -f "$dir/$name.svg" ] && names+=("$name")
  done
  for f in "$dir"/*.svg; do
    name="$(basename "$f" .svg)"
    case " ${names[*]} " in *" $name "*) ;; *) names+=("$name") ;; esac
  done
  cat <<'HTML'
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Docket · system architecture</title>
<style>
  :root { color-scheme: light; --fg: #18181b; --muted: #3f3f46; --line: #d4d4d8; }
  body { margin: 0; font: 16px/1.6 -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, "Noto Sans", "Liberation Sans", sans-serif; color: var(--fg); background: #f4f4f5; }
  header, main, footer { max-width: 1600px; margin: 0 auto; padding: 0 24px; }
  header { padding-top: 36px; padding-bottom: 4px; }
  h1 { font-size: 28px; margin: 0 0 6px; letter-spacing: -0.01em; }
  h2 { font-size: 20px; margin: 0 0 8px; }
  p { margin: 0 0 12px; color: var(--muted); max-width: 75ch; }
  a { color: #1d4ed8; }
  nav { margin: 16px 0 8px; display: flex; flex-wrap: wrap; gap: 8px 18px; font-weight: 600; }
  section { background: #fff; border: 1px solid var(--line); border-radius: 10px; padding: 20px; margin: 20px 0; }
  .bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 0 0 10px; font-size: 15px; }
  .bar button { font: inherit; font-size: 14px; padding: 3px 10px; border: 1px solid var(--line); border-radius: 6px; background: #fafafa; color: var(--fg); cursor: pointer; }
  .bar button:hover { background: #e4e4e7; }
  .bar .pct { min-width: 4.5em; text-align: center; font-variant-numeric: tabular-nums; }
  .bar .links { margin-left: auto; }
  .view { overflow: auto; max-height: 80vh; border: 1px solid var(--line); border-radius: 6px; background: #fff; cursor: grab; }
  .view.drag { cursor: grabbing; user-select: none; }
  .view img { display: block; max-width: none; height: auto; margin: 0 auto; }
  footer { padding-top: 8px; padding-bottom: 48px; color: var(--muted); font-size: 14px; }
</style>
</head>
<body>
<header>
<h1>System architecture</h1>
<p>PlantUML diagrams of the labeler: the production design first (the figures in DESIGN.md), then the system as built. Each diagram opens as large as its text needs to stay readable: drag or scroll to move around it, use Fit and the zoom buttons to change the scale, or open the SVG on its own. <a href="../">Back to the analyst UI</a>.</p>
<nav>
HTML
  for name in "${names[@]}"; do
    printf '<a href="#%s">%s</a>\n' "$name" "$name"
  done
  printf '</nav>\n</header>\n<main>\n'
  for name in "${names[@]}"; do
    title="$(sed -n 's/^[[:space:]]*title[[:space:]]\{1,\}//p' "$dir/$name.puml" 2>/dev/null | head -1)"
    [ -n "$title" ] || title="$name"
    title="$(printf '%s' "$title" | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g; s/"/\&quot;/g')"
    printf '<section id="%s">\n<h2>%s</h2>\n<div class="bar"><button type="button" data-zoom="fit">Fit</button><button type="button" data-zoom="out" aria-label="Zoom out">&minus;</button><span class="pct">100%%</span><button type="button" data-zoom="in" aria-label="Zoom in">+</button><button type="button" data-zoom="1">Actual size</button><span class="links"><a href="%s.svg">Open SVG</a> · <a href="%s.png">PNG</a> · <a href="%s.puml.txt">PlantUML source</a></span></div>\n<div class="view"><img src="%s.svg" alt="%s" draggable="false"></div>\n</section>\n' \
      "$name" "$title" "$name" "$name" "$name" "$name" "$title"
  done
  printf '</main>\n<footer>Diagrams from commit %s (docs/design/architecture/).</footer>\n' "$rev"
  cat <<'HTML'
<script>
// Per diagram: opens at its top-left, fitted to the box width when that keeps the smallest diagram
// text (13 px: technology tags, notes) at 11 px or more, else as large as that limit allows; Fit and
// the zoom buttons change the scale, dragging pans.
const SMALLEST_TEXT = 13, MIN_ON_SCREEN = 11;
for (const sec of document.querySelectorAll("section")) {
  const view = sec.querySelector(".view"), img = view.querySelector("img"), pct = sec.querySelector(".pct");
  let scale = 1;
  const apply = () => {
    if (!img.naturalWidth) return;
    img.style.width = Math.round(img.naturalWidth * scale) + "px";
    pct.textContent = Math.round(scale * 100) + "%";
  };
  const fit = () => Math.min(1, (view.clientWidth - 2) / img.naturalWidth);
  const first = () => {
    if (!img.naturalWidth) return;
    scale = Math.max(fit(), Math.min(1, MIN_ON_SCREEN / SMALLEST_TEXT));
    apply();
    view.scrollTo(0, 0);
  };
  img.addEventListener("load", first);
  if (img.complete) first();
  sec.querySelector(".bar").addEventListener("click", (e) => {
    const z = e.target.dataset && e.target.dataset.zoom;
    if (!z || !img.naturalWidth) return;
    scale = z === "fit" ? fit() : z === "1" ? 1 : Math.max(0.1, Math.min(4, scale * (z === "in" ? 1.25 : 0.8)));
    apply();
  });
  let drag = null;
  view.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    drag = { x: e.clientX, y: e.clientY, l: view.scrollLeft, t: view.scrollTop };
    view.classList.add("drag");
    view.setPointerCapture(e.pointerId);
  });
  view.addEventListener("pointermove", (e) => {
    if (!drag) return;
    view.scrollLeft = drag.l - (e.clientX - drag.x);
    view.scrollTop = drag.t - (e.clientY - drag.y);
  });
  const end = () => { drag = null; view.classList.remove("drag"); };
  view.addEventListener("pointerup", end);
  view.addEventListener("pointercancel", end);
}
</script>
</body>
</html>
HTML
}

mkdir -p "$STAGE_ROOT"
if git -C "$STAGE_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
  fail "stage $STAGE_ROOT is inside a git repository; Vercel would block the deploy (see the header)"
fi
SITE="$STAGE_ROOT/site-$SHA"
[ "$DOCS_SHA" != "$SHA" ] && SITE="$SITE-docs-$DOCS_SHA"
if [ ! -f "$SITE/VERSION" ]; then
  mkdir -p "$SITE"
  git -C "$ROOT" archive "$SHA" src/labeler/ui/static | tar -x --strip-components=4 -C "$SITE"
  if [ "$HAS_ARCH" = 1 ]; then
    git -C "$ROOT" archive "$DOCS_SHA" "$ARCH" | tar -x --strip-components=2 -C "$SITE"
    for f in "$SITE"/architecture/*.puml; do cp "$f" "$f.txt"; done
    architecture_index "$SITE/architecture" "$DOCS_SHA" > "$SITE/architecture/index.html"
  fi
  cp "$ROOT/deploy/vercel/vercel.json" "$SITE/vercel.json"
  printf 'ui %s\ndiagrams %s\n' "$SHA" "$([ "$HAS_ARCH" = 1 ] && echo "$DOCS_SHA" || echo none)" > "$SITE/VERSION"
fi

VERCEL_TOKEN="$(cat "$TOKEN_FILE")"
export VERCEL_TOKEN
if [ -d "$STAGE_ROOT/.vercel" ]; then
  mkdir -p "$SITE/.vercel"
  cp "$STAGE_ROOT/.vercel/project.json" "$SITE/.vercel/project.json"
else
  "$VERCEL" link --yes --project "$PROJECT" --cwd "$SITE" < /dev/null >/dev/null
  mkdir -p "$STAGE_ROOT/.vercel"
  cp "$SITE/.vercel/project.json" "$STAGE_ROOT/.vercel/project.json"
fi

OUT="$STAGE_ROOT/deploy-$SHA.json"
"$VERCEL" deploy "$SITE" --prod --yes < /dev/null > "$OUT"
field() { node -e 'const j=JSON.parse(require("fs").readFileSync(0,"utf8"));const v=process.argv[1].split(".").reduce((o,k)=>o==null?o:o[k],j);if(v!=null)console.log(v)' "$1"; }
DEPLOYMENT="$(node -e '
const j = JSON.parse(require("fs").readFileSync(0, "utf8"));
const direct = j.url || (j.deployment && j.deployment.url);
const inspect = (j.next || []).map((n) => /^vercel inspect (\S+)$/.exec(n.command || "")).find(Boolean);
const v = direct || (inspect && inspect[1]);
if (v) console.log(String(v).replace(/^https:\/\//, ""));' < "$OUT")"
[ -n "$DEPLOYMENT" ] || fail "no deployment URL in $OUT"
INFO="$("$VERCEL" inspect "$DEPLOYMENT" --json < /dev/null 2>/dev/null)"
STATE="$(field readyState <<< "$INFO")"
[ "$STATE" = READY ] || fail "deployment $DEPLOYMENT is $STATE"
ALIAS="$(field aliases.0 <<< "$INFO")"
URL="https://${ALIAS:-$DEPLOYMENT}"
echo "deployed $SHA to $PROJECT ($STATE): $URL  (deployment https://$DEPLOYMENT)"
[ "$HAS_ARCH" = 1 ] && echo "diagrams from $DOCS_SHA: $URL/architecture/"
exit 0
