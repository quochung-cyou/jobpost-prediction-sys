#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
JAR="${PLANTUML_JAR:-$HOME/tools/plantuml/plantuml.jar}"
DOT="${GRAPHVIZ_DOT:-$HOME/tools/graphviz-env/bin/dot}"
[ -f "$JAR" ] || { echo "PlantUML jar not found: $JAR (set PLANTUML_JAR)" >&2; exit 1; }
[ -x "$DOT" ] || { echo "Graphviz dot not found: $DOT (set GRAPHVIZ_DOT)" >&2; exit 1; }

cd "$DIR"
if [ "$#" -gt 0 ]; then
  files=()
  for n in "$@"; do files+=("${n%.puml}.puml"); done
else
  files=(*.puml)
fi
for t in svg png; do
  nice -n 19 java -Djava.awt.headless=true -DPLANTUML_LIMIT_SIZE=32768 -jar "$JAR" \
    -graphvizdot "$DOT" -t"$t" "${files[@]}"
done
svgs=()
for f in "${files[@]}"; do svgs+=("${f%.puml}.svg"); done
python3 -I "$DIR/svg_text.py" "${svgs[@]}"
