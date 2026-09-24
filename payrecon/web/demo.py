"""Stateless hosted demo (roadmap 3.5): synthetic months only, nothing stored on the server.

    python -m payrecon serve --demo          # locally
    PAYRECON_DEMO=1 + api/index.py           # on Vercel (see vercel.json)

/demo/<seed> generates a synthetic month in a temporary folder, reconciles it, renders the review page and
discards the files. Review decisions live in the visitor's browser (localStorage), downloads are regenerated
per request from the deterministic engine. There is no upload: real files are processed locally with
`payrecon serve`, or shared as an anonymised bundle.
"""
from __future__ import annotations

import json
import tempfile
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import example
from ..config import Config
from ..engine import reconcile
from ..export import write_xlsx
from ..load import load_folder
from ..models import BREAK_LABELS, Result
from ..explain import eur
from ..report import ORDER, REPORT_CSS, render_breaks, render_html, render_proof, to_json, write_entries
from ..review import CLASS_CHOICES
from ..synth import generate
from .app import TEMPLATES

MAX_SEED = 9999


@lru_cache(maxsize=32)
def synthetic_result(seed: int) -> tuple[Result, dict]:
    """Generate + reconcile once per process; the files never outlive this call."""
    with tempfile.TemporaryDirectory() as d:
        truth = generate(seed, d)
        cfg = Config()
        ds = load_folder(d, cfg)
        res = reconcile(ds, date.fromisoformat(truth["period_start"]), date.fromisoformat(truth["period_end"]),
                        date.fromisoformat(truth["as_of"]), cfg)
    meta = {"id": f"demo-{seed}", "period": truth["period_start"][:7], "as_of": truth["as_of"], "config": "",
            "synthetic_seed": seed, "planted": len(truth["breaks"]),
            "files": [{"name": n, "kind": k, "label": l, "evidence": "generated in the PSP's own format"} for n, k, l in (
                ("stripe_payout_reconciliation.csv", "stripe", "Stripe payout reconciliation report (itemized CSV)"),
                ("mollie_settlements.json", "mollie", "Mollie settlements (JSON)"),
                ("adyen_settlement_details.csv", "adyen", "Adyen settlement details report (CSV)"),
                ("bank_camt053.xml", "camt053", "Bank statement (ISO 20022 camt.053 XML)"),
                ("exact_transactionlines.json", "exact_json", "Exact Online TransactionLines (REST JSON)"))],
            "stats": res.stats}
    return res, meta


@lru_cache(maxsize=1)
def example_result() -> tuple[Result, dict]:
    res = example.run()
    meta = {"id": "demo-example", "period": "2026-08", "as_of": str(example.AS_OF), "config": "",
            "files": [{"name": "dataset.json", "kind": "dataset", "label": "payrecon dataset bundle",
                       "evidence": "hand-written worked example"}], "stats": res.stats}
    return res, meta


def download_body(res: Result, name: str, bundle=None) -> tuple[str, bytes]:
    """Regenerate a download from the result; `bundle` writes dataset.json when the example asks for it."""
    cfg = Config()
    if name in ("reviewed.xlsx", "breaks.xlsx"):
        with tempfile.NamedTemporaryFile(suffix=".xlsx") as f:
            write_xlsx(res, f.name, None, cfg)
            return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", Path(f.name).read_bytes()
    if name in ("journal_entries.csv", "journal_entries_reviewed.csv", "journal_entries_confirmed.csv"):
        with tempfile.NamedTemporaryFile(suffix=".csv") as f:
            write_entries(res, Path(f.name), cfg)
            return "text/csv", Path(f.name).read_bytes()
    if name == "report.html":
        return "text/html", render_html(res).encode()
    if name == "breaks.json":
        return "application/json", json.dumps(to_json(res), indent=2, default=str).encode()
    if name == "dataset.json" and bundle:
        with tempfile.NamedTemporaryFile(suffix=".json") as f:
            bundle(f.name)
            return "application/json", Path(f.name).read_bytes()
    raise HTTPException(404)


def result_context(res: Result, meta: dict) -> dict:
    breaks = to_json(res)["breaks"]
    order = [c.value for c in ORDER]
    groups = [{"cls": cls, "label": BREAK_LABELS[ORDER[order.index(cls)]], "breaks": bs,
               "total": sum(Decimal(b["amount"]) for b in bs)}
              for cls in order if (bs := [b for b in breaks if b["class"] == cls])]
    return {"run": meta, "proof": render_proof(res), "groups": groups, "decisions": {},
            "summary": {"open": len(breaks), "confirmed": 0, "changed": 0, "dismissed": 0},
            "classes": CLASS_CHOICES, "labels": {c.value: BREAK_LABELS[c] for c in ORDER}}


def create_demo_app() -> FastAPI:
    app = FastAPI(title="payrecon demo", docs_url=None, redoc_url=None)

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, name, {"css": REPORT_CSS, "demo": True, **ctx})

    def seed_of(seed: str) -> int:
        if not seed.isdigit() or int(seed) > MAX_SEED:
            raise HTTPException(404, "seed must be a number up to 9999")
        return int(seed)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return page(request, "demo_index.html", seeds=[3, 7, 11, 42])

    @app.post("/runs/synthetic")
    async def synthetic_redirect(request: Request):
        form = await request.form()
        return RedirectResponse(f"/demo/{seed_of(str(form.get('seed', '3')))}", status_code=303)

    @app.post("/runs")
    @app.post("/runs/{run_id}/decide")
    def refused(run_id: str = ""):
        raise HTTPException(403, "The hosted demo runs on synthetic data only; use `payrecon serve` locally for your own files.")

    @app.get("/demo/example", response_class=HTMLResponse)
    def worked_example(request: Request):
        res, meta = example_result()
        sums = {p.payout_id: "".join((" − " if l.net < 0 else " + ") + str(abs(l.net))
                                     for l in example.LINES if l.payout_id == p.payout_id).lstrip(" +")
                for p in example.PAYOUTS}
        return page(request, "example.html", run=meta, lines=example.LINES, payouts=example.PAYOUTS,
                    bank=example.BANK, ledger=example.LEDGER, clearing=example.CLEARING, sums=sums,
                    a=example.arithmetic(), planted=example.PLANTED, eur=eur,
                    proof=render_proof(res), breaks=render_breaks(res))

    @app.get("/demo/example/{name}")
    def worked_example_download(name: str):
        res, meta = example_result()
        media, body = download_body(res, name, bundle=example.write_bundle)
        return Response(body, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{meta["id"]}-{name}"'})

    @app.get("/demo/{seed}", response_class=HTMLResponse)
    def show(request: Request, seed: str):
        res, meta = synthetic_result(seed_of(seed))
        return page(request, "run.html", **result_context(res, meta))

    @app.get("/demo/{seed}/{name}")
    def download(seed: str, name: str):
        res, meta = synthetic_result(seed_of(seed))
        media, body = download_body(res, name)
        return Response(body, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{meta["id"]}-{name}"'})

    return app
