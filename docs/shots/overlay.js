({marks, css}) => {
  const COLOR = "#6d28d9";
  document.querySelectorAll("[data-ann]").forEach(e => e.remove());
  if (css) { const st = document.createElement("style"); st.dataset.ann = "1"; st.textContent = css; document.head.append(st); }
  const area = r => r.width * r.height;
  const find = ([sel, text, all]) => {
    const hits = [...document.querySelectorAll(sel)].filter(e => [].concat(text || []).every(t => (e.innerText || "").includes(t)))
      .map(e => e.getBoundingClientRect()).filter(r => r.width > 0);
    if (all) return hits;
    hits.sort((a, b) => area(a) - area(b));
    return hits.slice(0, 1);
  };
  const missing = [];
  for (const m of marks) {
    const rects = m.parts.flatMap(p => { const r = find(p); if (!r.length) missing.push(`${m.n}: ${p}`); return r; });
    if (!rects.length) continue;
    const pad = m.pad ?? 5;
    const x0 = Math.min(...rects.map(r => r.left)) - pad, y0 = Math.min(...rects.map(r => r.top)) - pad;
    const x1 = Math.max(...rects.map(r => r.right)) + pad, y1 = Math.max(...rects.map(r => r.bottom)) + pad;
    const ring = document.createElement("div");
    ring.dataset.ann = "1";
    Object.assign(ring.style, { position: "fixed", left: `${x0}px`, top: `${y0}px`, width: `${x1 - x0}px`,
      height: `${y1 - y0}px`, border: `3px solid ${COLOR}`, borderRadius: "10px", zIndex: 99999, pointerEvents: "none" });
    const badge = document.createElement("div");
    badge.dataset.ann = "1";
    const at = m.badge || "tl";
    const bx = at === "tr" || at === "r" ? x1 - 4 : x0 - 24, by = at === "l" || at === "r" ? (y0 + y1) / 2 - 14 : y0 - 14;
    Object.assign(badge.style, { position: "fixed", left: `${bx}px`, top: `${by}px`, width: "28px", height: "28px",
      borderRadius: "14px", background: COLOR, color: "white", font: "700 16px/28px Inter, sans-serif",
      textAlign: "center", zIndex: 100000, pointerEvents: "none" });
    badge.textContent = String(m.n);
    document.body.append(ring, badge);
  }
  return missing;
}
