"""Ingress entry point. Startup registers enabled printer targets, never scans."""
from aiohttp import web
from pathlib import Path

from backend import create_app


def build_app(**kwargs):
    app = create_app(**kwargs)
    static = Path(__file__).parent / "static"

    async def index(request):
        return web.FileResponse(static / "index.html")

    async def asset(request):
        return web.FileResponse(static / request.match_info["asset"])

    app.router.add_get("/", index)
    app.router.add_get("/{asset:app.js|style.css}", asset)
    return app


if __name__ == "__main__":
    web.run_app(build_app(), host="0.0.0.0", port=8099, access_log=None)
