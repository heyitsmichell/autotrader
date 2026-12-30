"""Compression and cache headers for the dashboard."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from app.api.app import create_app


@asynccontextmanager
async def _no_lifespan(app):
    yield


def test_gzip_and_asset_cache_headers(tmp_path):
    (tmp_path / "_next" / "static").mkdir(parents=True)
    (tmp_path / "_next" / "static" / "index-abc123.js").write_text("x=1;" * 1000)
    (tmp_path / "index.html").write_text("<head></head>" + "a" * 2000)
    app = create_app(lifespan=_no_lifespan, web_dir=tmp_path, token="t")
    with TestClient(app, base_url="http://127.0.0.1") as c:
        js = c.get("/_next/static/index-abc123.js", headers={"Accept-Encoding": "gzip"})
        assert js.headers["content-encoding"] == "gzip"
        assert "immutable" in js.headers["cache-control"]
        assert js.text == "x=1;" * 1000
        page = c.get("/", headers={"Accept-Encoding": "gzip"})
        assert page.headers["cache-control"] == "no-store"


def test_stream_path_is_never_compressed(tmp_path):
    app = create_app(lifespan=_no_lifespan, web_dir=tmp_path, token="t")

    async def big(request):
        return PlainTextResponse("a" * 5000)

    app.router.add_route("/api/stream-probe", big)
    app.router.routes.insert(0, app.router.routes.pop())
    with TestClient(app, base_url="http://127.0.0.1") as c:
        r = c.get("/api/stream-probe", headers={"Accept-Encoding": "gzip", "X-Trader-Token": "t"})
        assert "content-encoding" not in r.headers
