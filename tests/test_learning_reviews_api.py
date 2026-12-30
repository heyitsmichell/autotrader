"""GET /api/learning/reviews: empty state, rows and the capped draft."""

from types import SimpleNamespace

from app.api import learning


def _request(rows):
    db = SimpleNamespace(reviews=lambda limit: rows[:limit])
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db)))


def test_empty_table_and_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(learning, "proposed_lessons_path", lambda: tmp_path / "none.md")
    assert learning.learning_reviews(_request([])) == {
        "reviews": [], "draft": {"text": "", "truncated": False}}


def test_rows_and_capped_draft(tmp_path, monkeypatch):
    path = tmp_path / "lessons.proposed.md"
    path.write_text("<!-- header -->\n" + "x" * (learning.MAX_DRAFT_BYTES + 10), encoding="utf-8")
    monkeypatch.setattr(learning, "proposed_lessons_path", lambda: path)
    out = learning.learning_reviews(_request([{"id": 1, "status": "ok", "stats": "{}"}]))
    assert out["reviews"][0]["id"] == 1 and "stats" not in out["reviews"][0]
    assert out["draft"]["truncated"] and out["draft"]["text"].startswith("x")
