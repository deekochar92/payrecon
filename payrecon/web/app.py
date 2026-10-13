"""Local web app (roadmap 3.2): upload exports, auto-detect their formats, reconcile, read the report.

    python -m payrecon serve --port 8765 --data-dir payrecon_runs

Every run lives in <data-dir>/<run id>/ with the uploaded files under input/ and the outputs next to them;
nothing leaves the machine. The web layer is the only part of payrecon with third-party dependencies
(fastapi, jinja2, python-multipart, uvicorn: `pip install .[web]`); the engine stays stdlib.
"""
from __future__ import annotations

import calendar
import json
import re
import secrets
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..config import Config
from ..detect import KINDS, detect
from ..engine import reconcile
from ..load import load_files, load_folder
from ..models import BREAK_LABELS
from ..export import write_xlsx
from ..report import ORDER, REPORT_CSS, render_proof, render_proof_data, write_all, write_entries
from ..review import CLASS_CHOICES, decide, load_decisions, summary
from ..synth import generate

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _period(s: str) -> tuple[date, date]:
    y, m = map(int, s.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _last_month() -> str:
    t = date.today().replace(day=1)
    prev = (t.replace(year=t.year - 1, month=12) if t.month == 1 else t.replace(month=t.month - 1))
    return f"{prev:%Y-%m}"


def create_app(data_dir: str | Path = "payrecon_runs", configs_dir: str | Path = "config") -> FastAPI:
    data = Path(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    configs = Path(configs_dir)
    app = FastAPI(title="payrecon", docs_url=None, redoc_url=None)

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, name, {"css": REPORT_CSS, "kinds": KINDS, **ctx})

    def run_dir(run_id: str) -> Path:
        if SAFE_NAME.search(run_id) or not (data / run_id).is_dir():
            raise HTTPException(404, "no such run")
        return data / run_id

    def config_choices() -> list[str]:
        return sorted(p.name for p in configs.glob("*.json")) if configs.is_dir() else []

    def do_run(rd: Path, period: str, as_of: str, config_name: str, files: list[Path]) -> dict:
        cfg = Config.load(str(configs / config_name)) if config_name else Config()
        ds, dets = load_files(files, cfg)
        start, end = _period(period)
        res = reconcile(ds, start, end, date.fromisoformat(as_of), cfg)
        write_all(res, rd, cfg)
        meta = {"id": rd.name, "period": period, "as_of": as_of, "config": config_name or "",
                "created": date.today().isoformat(),
                "files": [{"name": Path(p).name, "kind": d.kind, "label": d.label, "evidence": d.evidence}
                          for p, d in dets.items()],
                "stats": res.stats}
        (rd / "run.json").write_text(json.dumps(meta, indent=2))
        (rd / "proof.html").write_text(render_proof(res))
        return meta

    def review_context(rd: Path) -> dict:
        meta = json.loads((rd / "run.json").read_text())
        breaks = json.loads((rd / "breaks.json").read_text())["breaks"]
        decisions = load_decisions(rd)
        order = [c.value for c in ORDER]
        groups = []
        for cls in order:
            bs = [b for b in breaks if b["class"] == cls]
            if bs:
                groups.append({"cls": cls, "label": BREAK_LABELS[ORDER[order.index(cls)]], "breaks": bs,
                               "total": sum(Decimal(b["amount"]) for b in bs)})
        return {"run": meta, "proof": render_proof_data(json.loads((rd / "breaks.json").read_text())), "groups": groups,
                "decisions": decisions, "summary": summary(breaks, decisions), "classes": CLASS_CHOICES,
                "labels": {c.value: BREAK_LABELS[c] for c in ORDER}}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        runs = sorted((json.loads(p.read_text()) for p in data.glob("*/run.json")),
                      key=lambda m: m["id"], reverse=True)
        return page(request, "index.html", period=_last_month(), as_of=date.today().isoformat(),
                    configs=config_choices(), runs=runs[:20])

    @app.post("/runs")
    async def create_run(request: Request, period: str = Form(...), as_of: str = Form(...),
                         config: str = Form(""), files: list[UploadFile] = File(default=[])):
        if not re.fullmatch(r"\d{4}-\d{2}", period):
            raise HTTPException(400, "period must be YYYY-MM")
        if config and config not in config_choices():
            raise HTTPException(400, "unknown config")
        rd = data / f"{date.today():%Y%m%d}-{secrets.token_hex(3)}"
        inp = rd / "input"
        inp.mkdir(parents=True)
        saved = []
        for f in files:
            if not f.filename:
                continue
            name = SAFE_NAME.sub("_", Path(f.filename).name) or "file"
            target = inp / name
            target.write_bytes(await f.read())
            saved.append(target)
        if not saved:
            shutil.rmtree(rd)
            return page(request, "index.html", period=period, as_of=as_of, configs=config_choices(),
                        runs=[], error="Choose at least one file.")
        try:
            do_run(rd, period, as_of, config, saved)
        except ValueError as e:
            dets = [{"name": p.name, "det": detect(p)} for p in saved]
            shutil.rmtree(rd)
            return page(request, "index.html", period=period, as_of=as_of, configs=config_choices(),
                        runs=[], error=str(e), detections=dets)
        return RedirectResponse(f"/runs/{rd.name}", status_code=303)

    @app.post("/runs/synthetic")
    def synthetic_run(request: Request, seed: int = Form(3)):
        rd = data / f"{date.today():%Y%m%d}-synth{seed}-{secrets.token_hex(2)}"
        inp = rd / "input"
        truth = generate(seed, inp)
        files = sorted(p for p in inp.iterdir() if p.name != "ground_truth.json"
                       and p.name not in ("exact_transactionlines.json", "exact_transactions.csv"))
        meta = do_run(rd, truth["period_start"][:7], truth["as_of"], "", files)
        meta["synthetic_seed"] = seed
        (rd / "run.json").write_text(json.dumps(meta, indent=2))
        return RedirectResponse(f"/runs/{rd.name}", status_code=303)

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def show_run(request: Request, run_id: str):
        return page(request, "run.html", **review_context(run_dir(run_id)))

    @app.post("/runs/{run_id}/decide")
    def decide_break(request: Request, run_id: str, break_id: str = Form(...), action: str = Form(...),
                     new_class: str = Form(""), comment: str = Form("")):
        rd = run_dir(run_id)
        valid = {b["id"] for b in json.loads((rd / "breaks.json").read_text())["breaks"]}
        try:
            decide(rd, break_id, action, new_class, comment, valid)
        except ValueError as e:
            return page(request, "run.html", **review_context(rd), error=str(e), error_break=break_id)
        return RedirectResponse(f"/runs/{run_id}#review", status_code=303)

    def result_of(rd: Path):
        """Re-run the deterministic engine from the stored inputs (a Result is not persisted)."""
        meta = json.loads((rd / "run.json").read_text())
        cfg = Config.load(str(configs / meta["config"])) if meta.get("config") else Config()
        files = [rd / "input" / f["name"] for f in meta["files"]]
        ds, _ = load_files(files, cfg)
        start, end = _period(meta["period"])
        return reconcile(ds, start, end, date.fromisoformat(meta["as_of"]), cfg), cfg

    @app.get("/runs/{run_id}/{name}")
    def download(run_id: str, name: str):
        rd = run_dir(run_id)
        static = ("report.html", "journal_entries.csv", "breaks.json", "breaks.xlsx")
        reviewed = ("reviewed.xlsx", "journal_entries_reviewed.csv", "journal_entries_confirmed.csv")
        if name not in static + reviewed:
            raise HTTPException(404)
        if name in reviewed:                      # exports with the current decisions applied
            res, cfg = result_of(rd)
            decisions = load_decisions(rd)
            if name == "reviewed.xlsx":
                write_xlsx(res, rd / name, decisions, cfg)
            else:
                write_entries(res, rd / name, cfg, decisions, confirmed_only=name.startswith("journal_entries_confirmed"))
        if not (rd / name).exists():
            raise HTTPException(404, f"{name} was not produced for this run")
        return FileResponse(rd / name, filename=f"{run_id}-{name}")

    return app


def serve(host: str = "127.0.0.1", port: int = 8765, data_dir: str = "payrecon_runs", demo: bool = False,
          hosted: bool = False) -> None:
    import uvicorn
    if hosted:
        import os
        from ..hosted.app import create_hosted_app
        if not os.environ.get("PAYRECON_SECRET"):
            os.environ["PAYRECON_SECRET"] = "dev-only-secret-change-me-0123456789"
            print("PAYRECON_SECRET not set: using a development secret. Never do this with real data.")
        uvicorn.run(create_hosted_app(), host=host, port=port, proxy_headers=True)
    elif demo:
        from .demo import create_demo_app
        uvicorn.run(create_demo_app(), host=host, port=port)
    else:
        uvicorn.run(create_app(data_dir), host=host, port=port)
