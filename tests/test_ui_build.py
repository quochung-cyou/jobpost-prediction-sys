from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from labeler import REPO_ROOT

WEB = REPO_ROOT / "web"
STATIC = REPO_ROOT / "src" / "labeler" / "ui" / "static"


def source_files(root: Path = WEB) -> list[str]:
    out: list[str] = []
    for path in root.iterdir():
        if path.name.startswith("."):
            continue
        rel = path.relative_to(WEB).as_posix()
        if rel in ("node_modules", "README.md"):
            continue
        if path.is_dir():
            out.extend(source_files(path))
        else:
            out.append(rel)
    return out


def source_hash() -> tuple[str, int]:
    files = sorted(source_files())
    h = hashlib.sha256()
    for rel in files:
        digest = hashlib.sha256((WEB / rel).read_bytes()).hexdigest()
        h.update(f"{rel}\0{digest}\n".encode())
    return h.hexdigest(), len(files)


def test_bundle_is_built_from_the_current_sources():
    stamp = json.loads((STATIC / "build.json").read_text())
    sha, n = source_hash()
    assert (stamp["source_sha256"], stamp["source_files"]) == (sha, n), (
        "src/labeler/ui/static/ is stale: run `npm run build` in web/ and commit the result")


def test_index_loads_only_bundled_files():
    html = (STATIC / "index.html").read_text()
    refs = re.findall(r'(?:src|href)="([^"]+)"', html)
    assert refs, "index.html loads nothing"
    for ref in refs:
        assert not re.match(r"^(?:[a-z]+:)?//", ref), f"external reference {ref}"
        assert ref.startswith("./"), f"{ref} is not relative to index.html"
        assert (STATIC / ref).is_file(), f"{ref} is not in the bundle"


def test_mock_fixtures_are_bundled_unchanged():
    src = sorted(p.name for p in (WEB / "public" / "mock").glob("*.json"))
    assert src, "no fixtures in web/public/mock"
    for name in src:
        assert (STATIC / "mock" / name).read_bytes() == (WEB / "public" / "mock" / name).read_bytes(), name


def test_no_raw_html_sinks_in_the_sources():
    sinks = re.compile(r"dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML|document\.write")
    hits = []
    for path in sorted((WEB / "src").rglob("*")):
        if path.suffix in (".ts", ".tsx", ".js", ".jsx") and path.is_file():
            for i, line in enumerate(path.read_text().splitlines(), 1):
                if sinks.search(line):
                    hits.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{i}: {line.strip()}")
    assert not hits, "\n".join(hits)
