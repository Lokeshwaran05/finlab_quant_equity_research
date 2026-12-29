"""Local web page over the company graph: http://127.0.0.1:8050. It only reads Neo4j."""

import argparse
import logging
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from common import EQUITY_DIR, GraphError, cli, connect

PAGE = EQUITY_DIR / "dashboard"
HOST = "127.0.0.1"  # this PC only: the page has no login

# A link holds from its `from` day until the day before `to`, as in export.py.
CURRENT = "r.`from` <= $today AND (r.`to` IS NULL OR r.`to` > $today)"
COMPANIES_QUERY = f"""
MATCH (c:Company)
RETURN c.company_id AS id, c.name AS name, c.symbol AS symbol, c.isin AS isin, c.listed AS listed,
  [(c)-[r:IN_SECTOR]->(s:Sector) WHERE {CURRENT} | s.name] AS sectors,
  [(c)-[r:HAS_CAP]->(k:Cap) WHERE {CURRENT} | k.name] AS caps,
  [(c)-[r:PART_OF]->(g:`Group`) WHERE {CURRENT} | g.name] AS groups,
  [(c)-[r:MEMBER_OF]->(i:`Index`) WHERE {CURRENT} | i.name] AS indices,
  [(o:Company)-[r:OWNS]->(c)
    | {{name: o.name, percent: r.percent, as_of: toString(r.as_of)}}] AS owners
ORDER BY toLower(c.name)
"""
INDICES_QUERY = "MATCH (i:`Index`) RETURN i.name AS name, i.category AS category ORDER BY i.name"

Connect = Callable[[], AbstractContextManager[Any]]


def read_dashboard(session: Any, now: datetime) -> dict[str, Any]:
    """Everything the page shows, as it is today."""
    today = now.date()
    companies = [dict(row) for row in session.run(COMPANIES_QUERY, today=today)]
    indices = [dict(row) for row in session.run(INDICES_QUERY)]
    place = {index["name"]: number for number, index in enumerate(indices)}
    for company in companies:  # numbers instead of names keep the reply small
        company["indices"] = sorted(place[name] for name in company["indices"])
    return {
        "read_at": now.isoformat(timespec="seconds"),
        "companies": companies,
        "indices": indices,
    }


def create_app(open_graph: Connect = connect) -> FastAPI:
    app = FastAPI(title="Equity dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    # Another website must not be able to reach this page through a host name of its own.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    @app.middleware("http")
    async def headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(GraphError)
    async def graph_error(_: Request, exc: GraphError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=503)

    @app.get("/api/graph")
    def graph() -> dict[str, Any]:
        with open_graph() as session:
            return read_dashboard(session, datetime.now().astimezone())

    app.mount("/", StaticFiles(directory=PAGE, html=True))
    return app


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8050)
    port = parser.parse_args().port
    # Neo4j warns that no link has a `to` yet, which is expected.
    logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
    with connect():
        pass  # stop here, with a clear message, if Neo4j is not running
    print(f"Equity dashboard: http://{HOST}:{port}  (Ctrl+C stops it)")
    uvicorn.run(create_app(), host=HOST, port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    cli(main)
