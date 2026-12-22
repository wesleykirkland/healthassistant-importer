"""The web app: sign in, pick a chart and upload, check what was read, import.

It is meant to run on your own machine (127.0.0.1) for one person at a time.
Everything stays in memory: the uploads, what was read from them and the Health
Assistant session are gone when you sign out or stop the app. The session cookie is
``SameSite=Strict`` (another site cannot post to the app with it) and the app
answers only to the host names in ``allowed_hosts`` (no DNS rebinding).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from phr_sync.clients import HealthAssistant, SyncError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ha_importer import __version__, health, importer, labs, preview, readers
from ha_importer.config import Settings, Source
from ha_importer.document import Document, ReadError
from ha_importer.model import Extraction

HERE = Path(__file__).parent
COOKIE = "ha_importer"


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

    def plan(self, chart: health.Patient) -> preview.DocumentPlan | None:
        if self.extraction is None:
            return None
        return preview.plan(
            self.extraction,
            excluded=self.excluded,
            chart_birth_date=chart.birth_date,
            chart_confirmed=self.chart_confirmed,
        )


@dataclass
class Batch:
    id: str
    chart: health.Patient
    source: Source
    uploads: list[Upload]
    done: bool = False


@dataclass
class Session:
    ha: HealthAssistant
    email: str
    batches: dict[str, Batch] = field(default_factory=dict)


def create_app(settings: Settings, transport: httpx.BaseTransport | None = None) -> FastAPI:
    """The app. ``transport``: how to reach Health Assistant (tests pass a fake)."""
    app = FastAPI(
        title="healthassistant-importer",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    pages = Jinja2Templates(directory=HERE / "templates")
    sessions: dict[str, Session] = {}
    app.state.sessions = sessions

    def session_of(request: Request) -> Session | None:
        return sessions.get(request.cookies.get(COOKIE, ""))

    def render(request: Request, name: str, status: int = 200, **context) -> HTMLResponse:
        context.setdefault("settings", settings)
        context.setdefault("version", __version__)
        return pages.TemplateResponse(request, name, context, status_code=status)

    def to_login() -> RedirectResponse:
        return RedirectResponse("/", status_code=303)

    def signed_out(request: Request, session: Session, exc: SyncError) -> HTMLResponse:
        """Health Assistant dropped the session: forget it and ask to sign in again."""
        sessions.pop(request.cookies.get(COOKIE, ""), None)
        session.ha.close()
        return render(request, "login.html", 401, error=f"Signed out: {exc}")

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> str:
        return "ok"

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> Response:
        session = session_of(request)
        if session is None:
            return render(request, "login.html")
        try:
            charts = health.patients(session.ha)
        except SyncError as exc:
            return signed_out(request, session, exc)
        return render(request, "upload.html", session=session, charts=charts)

    @app.post("/login", response_class=HTMLResponse)
    def login(
        request: Request,
        email: Annotated[str, Form()],
        password: Annotated[str, Form()],
    ) -> Response:
        try:
            ha = health.sign_in(settings, email.strip(), password, transport)
        except SyncError as exc:
            return render(request, "login.html", 401, error=str(exc), email=email)
        token = secrets.token_urlsafe(32)
        sessions[token] = Session(ha, email.strip())
        response = to_login()
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict")
        return response

    @app.post("/logout")
    def logout(request: Request) -> Response:
        session = sessions.pop(request.cookies.get(COOKIE, ""), None)
        if session is not None:
            session.ha.close()
        response = to_login()
        response.delete_cookie(COOKIE)
        return response

    @app.post("/read", response_class=HTMLResponse)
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
        limit = settings.max_upload_mb * 1024 * 1024
        uploads = []
        for f in files:
            name = Path(f.filename or "upload").name
            data = await f.read(limit + 1)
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
            uploads.append(upload)
        batch = Batch(secrets.token_urlsafe(12), chart, source, uploads)
        session.batches[batch.id] = batch
        return RedirectResponse(f"/review/{batch.id}", status_code=303)

    def batch_of(request: Request, batch_id: str) -> tuple[Session, Batch] | None:
        session = session_of(request)
        if session is None or batch_id not in session.batches:
            return None
        return session, session.batches[batch_id]

    @app.get("/review/{batch_id}", response_class=HTMLResponse)
    def review(request: Request, batch_id: str) -> Response:
        found = batch_of(request, batch_id)
        if found is None:
            return to_login()
        session, batch = found
        plans = [u.plan(batch.chart) for u in batch.uploads]
        return render(
            request,
            "review.html",
            session=session,
            batch=batch,
            items=list(zip(batch.uploads, plans, strict=True)),
        )

    @app.post("/review/{batch_id}", response_class=HTMLResponse)
    async def confirm(request: Request, batch_id: str) -> Response:
        found = batch_of(request, batch_id)
        if found is None:
            return to_login()
        session, batch = found
        if batch.done:
            return RedirectResponse(f"/review/{batch_id}", status_code=303)
        form = await request.form()
        checked = set(form.getlist("include"))
        for i, upload in enumerate(batch.uploads):
            if upload.extraction is None:
                continue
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
        if form.get("action") != "import":
            return RedirectResponse(f"/review/{batch_id}", status_code=303)
        for upload in batch.uploads:
            plan = upload.plan(batch.chart)
            if plan is None or not plan.to_import:
                continue
            upload.outcome = importer.run(
                session.ha,
                [row.resource for row in plan.to_import],
                source_key=upload.extraction.source_key,
                patient_id=batch.chart.id,
                read_documents=upload.read_documents and upload.extraction.file_only,
            )
        batch.done = True
        return RedirectResponse(f"/review/{batch_id}", status_code=303)

    return app
