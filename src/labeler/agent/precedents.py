from __future__ import annotations

import hashlib
import threading

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from labeler.schemas import TEXT_FIELDS, Posting
from labeler.security.injection import sanitize

SNIPPET_CHARS = 280


def doc_text(p: Posting) -> str:
    return "\n".join(p.text_of(f) for f in TEXT_FIELDS)


def text_hash(p: Posting) -> str:
    return hashlib.sha256(" ".join(doc_text(p).split()).encode()).hexdigest()


class PrecedentIndex:
    def __init__(self, postings: list[Posting], gold: dict[str, int], min_df: int = 2, max_df: float = 0.5):
        self.postings = postings
        self.gold = np.array([int(gold[p.job_id]) for p in postings])
        self.ids = [p.job_id for p in postings]
        self.hashes = [text_hash(p) for p in postings]
        self.vec = TfidfVectorizer(
            min_df=min_df,
            max_df=max_df,
            sublinear_tf=True,
            ngram_range=(1, 2),
            max_features=200_000,
            dtype=np.float32,
        )
        self.X = self.vec.fit_transform([doc_text(p) for p in postings])

    def search(self, text: str, k: int = 3, exclude: Posting | None = None) -> list[dict]:
        q = self.vec.transform([text])
        sims = (self.X @ q.T).toarray().ravel()
        skip_id = exclude.job_id if exclude else None
        skip_hash = text_hash(exclude) if exclude else None
        out = []
        for i in np.argsort(-sims, kind="stable"):
            if len(out) >= k or sims[i] <= 0:
                break
            if self.ids[i] == skip_id or self.hashes[i] == skip_hash:
                continue
            p = self.postings[i]
            desc = " ".join(sanitize(p.description).split())
            hit = {
                "job_id": p.job_id,
                "similarity": round(float(sims[i]), 3),
                "recorded_outcome": "fraudulent" if self.gold[i] else "legitimate",
                "title": sanitize(p.text_of("title"))[:120],
                "company_profile_empty": None if p.company_profile is None else not p.company_profile.strip(),
                "description_start": desc[:SNIPPET_CHARS] + ("..." if len(desc) > SNIPPET_CHARS else ""),
            }
            out.append(hit)
        return out


_INDEX: PrecedentIndex | None = None
_LOCK = threading.Lock()


def get_index() -> PrecedentIndex:
    global _INDEX
    with _LOCK:
        if _INDEX is None:
            from labeler.data import load_split, to_postings

            df = load_split("dev_train")
            _INDEX = PrecedentIndex(
                to_postings(df), dict(zip(df.job_id, df.fraudulent.astype(int), strict=True))
            )
        return _INDEX
