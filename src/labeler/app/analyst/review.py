from __future__ import annotations

from typing import Any

from labeler.app.db import Connection, Row


class ReviewConflict(Exception):
    status_code = 409
    code = "review_conflict"

    def __init__(self, message: str, **info: Any):
        super().__init__(message)
        self.message = message
        self.info = info

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.info}


class NotFound(ReviewConflict):
    status_code = 404
    code = "not_found"


class LabelMoved(ReviewConflict):
    code = "label_moved"


class ContentChanged(ReviewConflict):
    code = "content_changed"


class LabelStale(ReviewConflict):
    code = "label_stale"


def check(conn: Connection, *, job_id: str, label_id: int, content_hash: str) -> tuple[Row, Row]:
    posting = conn.execute("SELECT * FROM postings WHERE job_id = ? FOR UPDATE", (job_id,)).fetchone()
    if posting is None or posting["current_label_id"] is None:
        raise NotFound(f"no label for posting {job_id!r}", job_id=job_id)
    label = conn.execute("SELECT * FROM labels WHERE id = ?", (posting["current_label_id"],)).fetchone()
    if label_id != label["id"]:
        raise LabelMoved(f"the label you reviewed ({label_id}) is no longer current; reload the posting (current label {label['id']})",
                         job_id=job_id, reviewed_label_id=label_id, current_label_id=label["id"], current_model_label=label["label"],
                         labeled_at=label["labeled_at"])
    if content_hash != posting["content_hash"]:
        raise ContentChanged("the posting was edited after you opened it; reload it", job_id=job_id, reviewed_content_hash=content_hash,
                             current_content_hash=posting["content_hash"])
    if label["content_hash"] != posting["content_hash"]:
        raise LabelStale("the posting was edited and its new content has no label yet; review it once it is labeled",
                         job_id=job_id, current_label_id=label["id"], current_content_hash=posting["content_hash"])
    return posting, label
