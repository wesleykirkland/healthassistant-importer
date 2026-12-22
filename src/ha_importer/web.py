"""The web app: sign in, pick a chart and upload, check what was read, import.

It is meant to run on your own machine (127.0.0.1) for one person at a time.
Everything stays in memory: the uploads, what was read from them and the Health
Assistant session are gone when you sign out or stop the app. The session cookie is
``HttpOnly``, ``SameSite=Strict`` (another site cannot post to the app with it) and
``Secure`` when the app is reached over https (behind a TLS proxy, uvicorn takes the
scheme from a trusted proxy's ``X-Forwarded-Proto``). The app answers only to the
host names in ``allowed_hosts`` (no DNS rebinding).
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from phr_sync.clients import HealthAssistant, SyncError
from starlette.datastructures import FormData
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ha_importer import (
    __version__,
    health,
    importer,
    labs,
    logs,
    loinc,
    preview,
    readers,
    telemetry,
)
from ha_importer.config import Settings, Source
from ha_importer.document import Document, ReadError
from ha_importer.existing import Existing
from ha_importer.model import Extraction

HERE = Path(__file__).parent
log = logging.getLogger(__name__)
COOKIE = "ha_importer"
LOGIN_PAGE = "login.html"
PAGES = Jinja2Templates(directory=HERE / "templates")


@dataclass
class Upload:
    """One file of a batch, read, with what the person chose on the confirmation screen."""

    filename: str
    extraction: Extraction | None = None
    error: str = ""
    excluded: set[str] = field(default_factory=set)
    chart_confirmed: bool = False
    read_documents: bool = False
    problems: list[str] = field(default_factory=list)  # corrections that could not be taken
    outcome: importer.Outcome | None = None

    def plan(
        self, chart: health.Patient, existing: Existing | None = None
    ) -> preview.DocumentPlan | None:
        if self.extraction is None:
            return None
        return preview.plan(
            self.extraction,
            excluded=self.excluded,
            chart_birth_date=chart.birth_date,
            chart_confirmed=self.chart_confirmed,
            existing=existing,
        )


@dataclass
class Batch:
    id: str
    chart: health.Patient
    source: Source
    uploads: list[Upload]
    done: bool = False
    # What Health Assistant had on the chart when the files were read.
    existing: Existing | None = None

    def plans(self) -> list[preview.DocumentPlan | None]:
        # Once imported, "already there" would describe what this batch just wrote.
        existing = None if self.done else self.existing
        return [u.plan(self.chart, existing) for u in self.uploads]


@dataclass
class Session:
    ha: HealthAssistant
    email: str
    batches: dict[str, Batch] = field(default_factory=dict)


@dataclass
class Shared:
    """What every request of one app needs: kept on ``app.state`` so each app has its own."""

    settings: Settings
    transport: httpx.BaseTransport | None
    table: loinc.Table
    sessions: dict[str, Session] = field(default_factory=dict)


router = APIRouter()


def create_app(settings: Settings, transport: httpx.BaseTransport | None = None) -> FastAPI:
    """The app. ``transport``: how to reach Health Assistant (tests pass a fake).
    Raises loinc.LoincError when LOINC's table is not there to read."""
    table = loinc.require(settings.loinc_table)
    app = FastAPI(
        title="healthassistant-importer",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.state.shared = Shared(settings, transport, table)
    app.include_router(router)
    app.add_exception_handler(Exception, unhandled)
    # A server span per request, named by its route template (never the path).
    FastAPIInstrumentor.instrument_app(
        app, excluded_urls="/healthz,/static/", exclude_spans=["receive", "send"]
    )
    return app


def unhandled(request: Request, exc: Exception) -> Response:
    """An exception no route handled: logged by type and route template, not its message."""
    route = getattr(request.scope.get("route"), "path", "(no route)")
    log.error(
        "unhandled %s on %s %s",
        logs.Safe(type(exc).__name__),
        logs.Safe(request.method),
        logs.Safe(route),
    )
    return PlainTextResponse("Internal Server Error", status_code=500)


def shared_of(request: Request) -> Shared:
    return request.app.state.shared


def session_of(request: Request) -> Session | None:
    return shared_of(request).sessions.get(request.cookies.get(COOKIE, ""))


def batch_of(request: Request, batch_id: str) -> tuple[Session, Batch] | None:
    session = session_of(request)
    if session is None or batch_id not in session.batches:
        return None
    return session, session.batches[batch_id]


def render(request: Request, name: str, status: int = 200, **context) -> HTMLResponse:
    context.setdefault("settings", shared_of(request).settings)
    context.setdefault("version", __version__)
    return PAGES.TemplateResponse(request, name, context, status_code=status)


def to_login() -> RedirectResponse:
    return RedirectResponse("/", status_code=303)


def to_review(batch_id: str) -> RedirectResponse:
    return RedirectResponse(f"/review/{batch_id}", status_code=303)


def signed_out(request: Request, session: Session, exc: SyncError) -> HTMLResponse:
    """Health Assistant dropped the session: forget it and ask to sign in again."""
    shared_of(request).sessions.pop(request.cookies.get(COOKIE, ""), None)
    session.ha.close()
    return render(request, LOGIN_PAGE, 401, error=f"Signed out: {exc}")


@router.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> Response:
    session = session_of(request)
    if session is None:
        return render(request, LOGIN_PAGE)
    try:
        charts = health.patients(session.ha)
    except SyncError as exc:
        return signed_out(request, session, exc)
    return render(request, "upload.html", session=session, charts=charts)


@router.post("/login", response_class=HTMLResponse)
def login(
    request: Request,
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
) -> Response:
    shared = shared_of(request)
    try:
        ha = health.sign_in(shared.settings, email.strip(), password, shared.transport)
    except SyncError as exc:
        log.info("sign-in refused")
        return render(request, LOGIN_PAGE, 401, error=str(exc), email=email)
    log.info("signed in")
    token = secrets.token_urlsafe(32)
    shared.sessions[token] = Session(ha, email.strip())
    response = to_login()
    # Secure only over https: the app normally runs on plain http://127.0.0.1, where
    # browsers would drop a Secure cookie and sign-in would never stick.
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return response


@router.post("/logout")
def logout(request: Request) -> Response:
    session = shared_of(request).sessions.pop(request.cookies.get(COOKIE, ""), None)
    if session is not None:
        session.ha.close()
    response = to_login()
    response.delete_cookie(COOKIE)
    return response


@router.post("/read", response_class=HTMLResponse)
async def read(
    request: Request,
    files: Annotated[list[UploadFile], File()],
    chart_id: Annotated[str, Form()],
    source_id: Annotated[str, Form()],
) -> Response:
    session = session_of(request)
    if session is None:
        return to_login()
    try:
        charts = {c.id: c for c in health.patients(session.ha)}
    except SyncError as exc:
        return signed_out(request, session, exc)
    settings = shared_of(request).settings
    chart, source = charts.get(chart_id), settings.source(source_id)
    if chart is None or source is None:
        return render(
            request,
            "upload.html",
            400,
            session=session,
            charts=list(charts.values()),
            error="Pick a chart and a provider.",
        )
    uploads = [await read_upload(f, source, settings) for f in files]
    batch = Batch(secrets.token_urlsafe(12), chart, source, uploads)
    if any(u.extraction is not None for u in uploads):
        # Read once per batch. A possible duplicate, or a reading Health Assistant would
        # link to no biomarker, starts unticked; from here on the
        # person's ticks decide (take_choices).
        batch.existing = Existing.load(
            session.ha, chart.id, settings.zone, shared_of(request).table
        )
        for upload, plan in zip(uploads, batch.plans(), strict=True):
            if plan is not None:
                upload.excluded = set(plan.left_out_at_first)
    session.batches[batch.id] = batch
    read_ok = sum(1 for u in uploads if u.extraction is not None)
    log.info("read %d files: %d read, %d not read", len(uploads), read_ok, len(uploads) - read_ok)
    return to_review(batch.id)


async def read_upload(file: UploadFile, source: Source, settings: Settings) -> Upload:
    """One uploaded file, read; what went wrong is kept on it for the review page."""
    limit = settings.max_upload_mb * 1024 * 1024
    name = Path(file.filename or "upload").name
    data = await file.read(limit + 1)
    upload = Upload(name)
    if not data:
        upload.error = "the file is empty"
    elif len(data) > limit:
        upload.error = f"larger than {settings.max_upload_mb} MB (max_upload_mb)"
    else:
        try:
            upload.extraction = readers.read(Document(name, data), source, settings)
        except (ReadError, ValueError) as exc:
            upload.error = str(exc)
    return upload


@router.get("/review/{batch_id}", response_class=HTMLResponse)
def review(request: Request, batch_id: str) -> Response:
    found = batch_of(request, batch_id)
    if found is None:
        return to_login()
    session, batch = found
    plans = batch.plans()
    return render(
        request,
        "review.html",
        session=session,
        batch=batch,
        items=list(zip(batch.uploads, plans, strict=True)),
    )


@router.post("/review/{batch_id}", response_class=HTMLResponse)
async def confirm(request: Request, batch_id: str) -> Response:
    found = batch_of(request, batch_id)
    if found is None:
        return to_login()
    session, batch = found
    if batch.done:
        return to_review(batch_id)
    form = await request.form()
    checked = set(form.getlist("include"))
    for i, upload in enumerate(batch.uploads):
        take_choices(upload, i, form, checked)
    if form.get("action") != "import":
        return to_review(batch_id)
    zone = shared_of(request).settings.zone
    for upload in batch.uploads:
        import_upload(session, batch, upload, zone)
    batch.done = True
    return to_review(batch_id)


def take_choices(upload: Upload, i: int, form: FormData, checked: set[str]) -> None:
    """What the person chose for the ``i``-th file of the batch on the review page."""
    if upload.extraction is None:  # nothing was read from it: nothing to choose
        return
    upload.problems = []
    upload.chart_confirmed = form.get(f"confirm_chart:{i}") == "on"
    upload.read_documents = form.get(f"read_documents:{i}") == "on"
    for item in upload.extraction.items:
        entered = str(form.get(f"value:{i}:{item.key}") or "").strip()
        if item.correctable and item.blocked and entered:
            try:
                labs.correct(item, entered)
            except ValueError as exc:
                upload.problems.append(f"{item.label}: {exc}")
    upload.excluded = {
        item.key for item in upload.extraction.items if f"{i}:{item.key}" not in checked
    }


def import_upload(session: Session, batch: Batch, upload: Upload, zone: ZoneInfo) -> None:
    # With what Health Assistant had: it says which new biomarkers to prepare (it
    # changes no tick: those are the person's, kept in upload.excluded).
    plan = upload.plan(batch.chart, batch.existing)
    if plan is None:
        return
    for row in plan.rows:
        where = preview.destination_slug(row.destination)
        telemetry.records.add(1, {"destination": where, "outcome": preview.outcome(row)})
    if not plan.to_import:
        return
    upload.outcome = importer.run(
        session.ha,
        [row.resource for row in plan.to_import],
        source_key=upload.extraction.source_key,
        patient_id=batch.chart.id,
        read_documents=upload.read_documents and upload.extraction.file_only,
        zone=zone,
        prepare=[row.prepare for row in plan.to_import if row.prepare is not None],
    )
