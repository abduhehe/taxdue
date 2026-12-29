"""FastAPI application entry point for TaxDue."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import services
from app.auth import (
    LoginRateLimiter,
    clear_session_cookie,
    client_ip,
    is_authenticated,
    set_session_cookie,
    verify_password,
)
from app.config import Settings, load_settings
from app.database import check_db_health, get_task_type_names, init_db

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
MAX_CSV_BYTES = 5 * 1024 * 1024  # 5 MB

logger = logging.getLogger("taxdue")


def _today(settings: Settings) -> date:
    return datetime.now(settings.tz).date()


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request", "").lower() == "true"


def _same_origin_ok(request: Request) -> bool:
    """Guard state-changing requests against cross-site form posts when Origin is present."""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return True
    origin = request.headers.get("origin")
    if not origin:
        return True
    parsed_origin = urlparse(origin)
    if not parsed_origin.netloc:
        return False
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    host = host.split(",", 1)[0].strip().lower()
    return parsed_origin.netloc.lower() == host


def _read_filters(request: Request, params: Any = None) -> dict[str, str]:
    src = params if params is not None else request.query_params

    def _pick(prefixed: str, plain: str, default: str = "") -> str:
        # Prefer prefixed f_* keys so hx-include="#filter-form" never collides with
        # task_type inputs inside the quick-add or inline-edit forms.
        if prefixed in src:
            return str(src.get(prefixed, default)).strip()
        if params is None and plain in src:
            return str(src.get(plain, default)).strip()
        return default

    status = _pick("f_status", "status", "active").lower()
    if status not in {"active", "filed", "all"}:
        status = "active"
    bucket = _pick("f_bucket", "bucket", "").lower()
    if bucket not in {"overdue", "due_1m", "due_3m", "due_6m", "later"}:
        bucket = ""
    task_type = _pick("f_task_type", "task_type", "")
    return {
        "q": _pick("f_q", "q", ""),
        "task_type": task_type,
        "status": status,
        "bucket": bucket,
    }


def _hx_auth_redirect() -> Response:
    return Response(status_code=204, headers={"HX-Redirect": "/login"})


def _redirect_login(request: Request) -> Response:
    if _is_htmx(request):
        return _hx_auth_redirect()
    return RedirectResponse(url="/login", status_code=303)


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    settings = custom_settings or load_settings()
    limiter = LoginRateLimiter()
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if settings.secret_key_ephemeral and settings.auth_enabled:
            logger.warning(
                "SECRET_KEY is not set; using an ephemeral key. Sessions will reset on container restart."
            )
        if not settings.auth_enabled:
            logger.warning(
                "APP_PASSWORD is empty; password gate is disabled. Set APP_PASSWORD in .env for protection."
            )
        init_db(
            settings.database_path,
            seed_demo=settings.seed_demo_data,
            today=_today(settings),
        )
        yield

    app = FastAPI(title=settings.app_title, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        if not _same_origin_ok(request):
            return JSONResponse({"detail": "Cross-origin request rejected."}, status_code=403)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    def render_base_context(request: Request, **extra: Any) -> dict[str, Any]:
        today = _today(settings)
        ctx: dict[str, Any] = {
            "request": request,
            "app_title": settings.app_title,
            "task_types": get_task_type_names(settings.database_path),
            "auth_enabled": settings.auth_enabled,
            "today_iso": today.isoformat(),
            "today_display": services.format_uk_date(today),
            "timezone": settings.timezone,
            "urgency_labels": services.URGENCY_LABELS,
        }
        ctx.update(extra)
        return ctx

    def render_state_response(
        request: Request,
        filters: dict[str, str],
        *,
        toast: dict[str, Any] | None = None,
        reset_quick_add: bool = False,
        quick_add_values: dict[str, str] | None = None,
        quick_add_error: str | None = None,
        import_result_html: str | None = None,
        hx_trigger: str | None = None,
    ) -> HTMLResponse:
        today = _today(settings)
        summary = services.compute_summary(settings.database_path, today)
        items = services.list_deadlines(
            settings.database_path,
            today,
            q=filters["q"],
            task_type=filters["task_type"],
            status=filters["status"],
            bucket=filters["bucket"],
        )

        parts: list[str] = []
        parts.append(
            templates.get_template("partials/deadline_table.html").render(
                render_base_context(request, items=items, filters=filters, summary=summary)
            )
        )
        parts.append(
            templates.get_template("partials/summary_cards.html").render(
                render_base_context(request, summary=summary, filters=filters, oob=True)
            )
        )
        if reset_quick_add or quick_add_error:
            parts.append(
                templates.get_template("partials/quick_add_form.html").render(
                    render_base_context(
                        request,
                        oob=True,
                        quick_add_values=quick_add_values or {},
                        quick_add_error=quick_add_error,
                        filters=filters,
                    )
                )
            )
        if toast:
            parts.append(
                templates.get_template("partials/toast.html").render(
                    render_base_context(request, toast=toast, oob=True)
                )
            )
        if import_result_html:
            parts.append(import_result_html)

        headers: dict[str, str] = {}
        if hx_trigger:
            headers["HX-Trigger"] = hx_trigger
        return HTMLResponse("\n".join(parts), headers=headers)

    @app.get("/health")
    async def health() -> JSONResponse:
        db_ok = check_db_health(settings.database_path)
        payload = {
            "status": "ok" if db_ok else "error",
            "database": "ok" if db_ok else "unreachable",
            "today": _today(settings).isoformat(),
        }
        return JSONResponse(payload, status_code=200 if db_ok else 503)

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        if is_authenticated(request, settings):
            return RedirectResponse(url="/", status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context=render_base_context(request, error=None),
        )

    @app.post("/login")
    async def login_submit(request: Request, password: str = Form("")):
        if not settings.auth_enabled:
            return RedirectResponse(url="/", status_code=303)

        ip = client_ip(request)
        if limiter.is_blocked(ip):
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context=render_base_context(
                    request,
                    error="Too many failed attempts. Please wait a minute and try again.",
                ),
                status_code=429,
            )

        if not verify_password(password, settings.app_password):
            limiter.record_failure(ip)
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context=render_base_context(request, error="Incorrect password."),
                status_code=401,
            )

        limiter.clear(ip)
        response = RedirectResponse(url="/", status_code=303)
        set_session_cookie(response, settings)
        return response

    @app.post("/logout")
    async def logout():
        response = RedirectResponse(url="/login", status_code=303)
        clear_session_cookie(response)
        return response

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        today = _today(settings)
        filters = _read_filters(request)
        summary = services.compute_summary(settings.database_path, today)
        items = services.list_deadlines(
            settings.database_path,
            today,
            q=filters["q"],
            task_type=filters["task_type"],
            status=filters["status"],
            bucket=filters["bucket"],
        )
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context=render_base_context(
                request,
                items=items,
                summary=summary,
                filters=filters,
                quick_add_values={},
                quick_add_error=None,
                oob=False,
            ),
        )

    @app.get("/history", response_class=HTMLResponse)
    async def history_view(request: Request):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        today = _today(settings)
        filters = _read_filters(request)
        filters["status"] = "filed"
        filters["bucket"] = ""
        summary = services.compute_summary(settings.database_path, today)
        items = services.list_deadlines(
            settings.database_path,
            today,
            q=filters["q"],
            task_type=filters["task_type"],
            status="filed",
        )
        return templates.TemplateResponse(
            request=request,
            name="history.html",
            context=render_base_context(
                request,
                items=items,
                summary=summary,
                filters=filters,
                oob=False,
            ),
        )

    @app.get("/deadlines", response_class=HTMLResponse)
    async def list_deadlines_partial(request: Request):
        if not is_authenticated(request, settings):
            return _redirect_login(request)
        filters = _read_filters(request)
        return render_state_response(request, filters)

    @app.post("/deadlines", response_class=HTMLResponse)
    async def add_deadline(request: Request):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        form = await request.form()
        filters = _read_filters(request, form)
        client_name = str(form.get("client_name", ""))
        task_type = str(form.get("task_type", ""))
        due_date = str(form.get("due_date", ""))
        reply_flag = 1 if str(form.get("waiting_for_reply", "")).strip().lower() in {"1", "true", "yes", "on"} else 0

        try:
            created = services.create_deadline(
                settings.database_path,
                client_name,
                task_type,
                due_date,
                _today(settings),
                waiting_for_reply=reply_flag,
            )
        except ValueError as exc:
            if not _is_htmx(request):
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return render_state_response(
                request,
                filters,
                quick_add_values={
                    "client_name": client_name,
                    "task_type": task_type,
                    "due_date": due_date,
                },
                quick_add_error=str(exc),
                toast={"kind": "error", "message": str(exc)},
            )

        if not _is_htmx(request):
            return RedirectResponse(url="/", status_code=303)

        # Keep newly added active items visible even if user was viewing "Filed"
        return render_state_response(
            request,
            filters,
            reset_quick_add=True,
            quick_add_values={"task_type": created["task_type"]},
            toast={
                "kind": "success",
                "message": f"Added {created['client_name']} — {created['task_type']} due {created['due_date_display']}.",
            },
            hx_trigger="quickAddReset",
        )

    @app.get("/deadlines/{deadline_id}/edit", response_class=HTMLResponse)
    async def edit_deadline_row(request: Request, deadline_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)
        item = services.get_deadline(settings.database_path, deadline_id, _today(settings))
        if not item:
            raise HTTPException(status_code=404, detail="Deadline not found.")
        return templates.TemplateResponse(
            request=request,
            name="partials/deadline_edit_row.html",
            context=render_base_context(request, item=item, error=None),
        )

    @app.get("/deadlines/{deadline_id}/row", response_class=HTMLResponse)
    async def get_deadline_row(request: Request, deadline_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)
        item = services.get_deadline(settings.database_path, deadline_id, _today(settings))
        if not item:
            raise HTTPException(status_code=404, detail="Deadline not found.")
        return templates.TemplateResponse(
            request=request,
            name="partials/deadline_row.html",
            context=render_base_context(request, item=item),
        )

    @app.put("/deadlines/{deadline_id}", response_class=HTMLResponse)
    @app.post("/deadlines/{deadline_id}", response_class=HTMLResponse)
    async def save_deadline(request: Request, deadline_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        form = await request.form()
        filters = _read_filters(request, form)
        client_name = str(form.get("client_name", ""))
        task_type = str(form.get("task_type", ""))
        due_date = str(form.get("due_date", ""))
        reply_raw = str(form.get("waiting_for_reply", "")).strip().lower()
        reply_flag = 1 if reply_raw in {"1", "true", "yes", "on"} else 0

        try:
            updated = services.update_deadline(
                settings.database_path,
                deadline_id,
                client_name,
                task_type,
                due_date,
                _today(settings),
                waiting_for_reply=reply_flag,
            )
        except ValueError as exc:
            existing = services.get_deadline(settings.database_path, deadline_id, _today(settings))
            if not existing:
                raise HTTPException(status_code=404, detail="Deadline not found.") from exc
            try:
                services.add_task_type(settings.database_path, task_type)
            except ValueError:
                pass
            existing["client_name"] = client_name
            existing["task_type"] = task_type
            existing["due_date"] = due_date
            return templates.TemplateResponse(
                request=request,
                name="partials/deadline_edit_row.html",
                context=render_base_context(request, item=existing, error=str(exc)),
                status_code=200,
                headers={"HX-Retarget": f"#deadline-row-{deadline_id}", "HX-Reswap": "outerHTML"},
            )

        if not updated:
            raise HTTPException(status_code=404, detail="Deadline not found.")

        return render_state_response(
            request,
            filters,
            toast={
                "kind": "success",
                "message": f"Updated {updated['client_name']} ({updated['due_date_display']}).",
            },
        )

    @app.post("/deadlines/{deadline_id}/file", response_class=HTMLResponse)
    async def file_deadline(
        request: Request,
        deadline_id: int,
        roll_forward: bool = Query(False),
    ):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        form = await request.form()
        filters = _read_filters(request, form)
        should_roll = roll_forward or str(form.get("roll_forward", "")).lower() in {"1", "true", "on", "yes"}

        filed, rolled = services.mark_filed(
            settings.database_path,
            deadline_id,
            _today(settings),
            roll_forward=should_roll,
        )
        if not filed:
            raise HTTPException(status_code=404, detail="Deadline not found.")

        if should_roll:
            if rolled:
                toast: dict[str, Any] = {
                    "kind": "success",
                    "message": (
                        f"Marked {filed['client_name']} filed & rolled forward to {rolled['due_date_display']}."
                    ),
                }
            else:
                toast = {
                    "kind": "success",
                    "message": (
                        f"Marked {filed['client_name']} filed (next year's deadline already exists)."
                    ),
                }
        else:
            toast = {
                "kind": "success",
                "message": f"Marked {filed['client_name']} — {filed['task_type']} as filed.",
                "action_label": "Roll +1 year",
                "action_url": f"/deadlines/{filed['id']}/roll-forward",
            }

        return render_state_response(request, filters, toast=toast)

    @app.post("/deadlines/{deadline_id}/roll-forward", response_class=HTMLResponse)
    async def roll_forward_route(request: Request, deadline_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        form = await request.form()
        filters = _read_filters(request, form)
        item, created_new = services.roll_forward_deadline(
            settings.database_path,
            deadline_id,
            _today(settings),
        )
        if not item:
            raise HTTPException(status_code=404, detail="Deadline not found.")

        if created_new:
            toast = {
                "kind": "success",
                "message": f"Rolled forward {item['client_name']} to {item['due_date_display']}.",
            }
        else:
            toast = {
                "kind": "info",
                "message": f"Next year's deadline ({item['due_date_display']}) already exists for {item['client_name']}.",
            }
        return render_state_response(request, filters, toast=toast)

    @app.post("/deadlines/{deadline_id}/reopen", response_class=HTMLResponse)
    async def reopen_route(request: Request, deadline_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        form = await request.form()
        filters = _read_filters(request, form)
        item = services.reopen_deadline(settings.database_path, deadline_id, _today(settings))
        if not item:
            raise HTTPException(status_code=404, detail="Deadline not found.")

        return render_state_response(
            request,
            filters,
            toast={
                "kind": "info",
                "message": f"Reopened {item['client_name']} — {item['task_type']}.",
            },
        )

    @app.post("/deadlines/{deadline_id}/toggle-waiting", response_class=HTMLResponse)
    async def toggle_waiting_route(request: Request, deadline_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        form = await request.form()
        filters = _read_filters(request, form)
        item = services.toggle_waiting_for_reply(
            settings.database_path, deadline_id, _today(settings)
        )
        if not item:
            raise HTTPException(status_code=404, detail="Deadline not found.")

        state = "waiting for customer reply" if item["waiting_for_reply"] else "no longer waiting"
        return render_state_response(
            request,
            filters,
            toast={
                "kind": "info",
                "message": f"{item['client_name']} — {state}.",
            },
        )

    @app.delete("/deadlines/{deadline_id}", response_class=HTMLResponse)
    async def remove_deadline(request: Request, deadline_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        filters = _read_filters(request)
        deleted = services.delete_deadline(settings.database_path, deadline_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Deadline not found.")

        return render_state_response(
            request,
            filters,
            toast={
                "kind": "info",
                "message": f"Deleted {deleted['client_name']} — {deleted['task_type']}.",
            },
        )

    @app.post("/import/csv", response_class=HTMLResponse)
    async def import_csv(
        request: Request,
        file: UploadFile = File(...),
        skip_duplicates: str = Form("true"),
    ):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        form = await request.form()
        filters = _read_filters(request, form)
        raw = await file.read(MAX_CSV_BYTES + 1)
        if len(raw) > MAX_CSV_BYTES:
            err_html = templates.get_template("partials/import_result.html").render(
                render_base_context(
                    request,
                    result=None,
                    fatal_error="CSV file exceeds the 5 MB limit.",
                )
            )
            return HTMLResponse(err_html)

        if not raw.strip():
            err_html = templates.get_template("partials/import_result.html").render(
                render_base_context(
                    request,
                    result=None,
                    fatal_error="The uploaded CSV file is empty.",
                )
            )
            return HTMLResponse(err_html)

        result = services.import_csv_bytes(
            settings.database_path,
            raw,
            skip_duplicates=skip_duplicates.lower() in {"1", "true", "on", "yes"},
        )
        today = _today(settings)
        summary = services.compute_summary(settings.database_path, today)
        items = services.list_deadlines(
            settings.database_path,
            today,
            q=filters["q"],
            task_type=filters["task_type"],
            status=filters["status"],
            bucket=filters["bucket"],
        )

        # Target is #import-result inside the modal; OOB-swap table, summary cards, and toast.
        parts = [
            templates.get_template("partials/import_result.html").render(
                render_base_context(request, result=result, fatal_error=None)
            ),
            templates.get_template("partials/deadline_table.html").render(
                render_base_context(request, items=items, filters=filters, summary=summary, oob=True)
            ),
            templates.get_template("partials/summary_cards.html").render(
                render_base_context(request, summary=summary, filters=filters, oob=True)
            ),
            templates.get_template("partials/toast.html").render(
                render_base_context(
                    request,
                    toast={
                        "kind": "success" if result.imported > 0 else "info",
                        "message": f"CSV import complete: {result.imported} added"
                        + (f", {result.duplicates_skipped} skipped" if result.duplicates_skipped else "")
                        + (f", {len(result.errors or [])} invalid" if result.errors else "")
                        + ".",
                    },
                    oob=True,
                )
            ),
        ]
        return HTMLResponse("\n".join(parts))

    def render_types_html(request: Request) -> HTMLResponse:
        types = services.list_task_type_stats(settings.database_path)
        body = templates.get_template("partials/types_manage.html").render(
            render_base_context(request, types=types)
        )
        return HTMLResponse(body)

    @app.get("/types/manage", response_class=HTMLResponse)
    async def manage_types(request: Request):
        if not is_authenticated(request, settings):
            return _redirect_login(request)
        return render_types_html(request)

    @app.post("/types/add", response_class=HTMLResponse)
    async def add_type(request: Request):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        form = await request.form()
        raw_name = str(form.get("new_type", ""))
        try:
            name, created = services.add_task_type(settings.database_path, raw_name)
        except ValueError as exc:
            toast = {"kind": "error", "message": str(exc)}
        else:
            toast = {
                "kind": "success" if created else "info",
                "message": f"Added task type '{name}'."
                if created
                else f"Task type '{name}' already existed.",
            }

        parts = [
            render_types_html(request).body.decode(),
            templates.get_template("partials/toast.html").render(
                render_base_context(request, toast=toast, oob=True)
            ),
        ]
        return HTMLResponse("\n".join(parts))

    @app.post("/types/{type_id}/delete", response_class=HTMLResponse)
    async def delete_type(request: Request, type_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)

        row, usage = services.delete_task_type(settings.database_path, type_id)
        if not row:
            toast = {"kind": "error", "message": "Task type not found."}
        elif usage:
            toast = {
                "kind": "warning",
                "message": f"'{row['name']}' is used by {usage} task(s) — cannot delete.",
            }
        else:
            toast = {"kind": "success", "message": f"Deleted task type '{row['name']}'."}

        parts = [
            render_types_html(request).body.decode(),
            templates.get_template("partials/toast.html").render(
                render_base_context(request, toast=toast, oob=True)
            ),
        ]
        return HTMLResponse("\n".join(parts))

    @app.get("/export/csv")
    async def export_csv(request: Request):
        if not is_authenticated(request, settings):
            return _redirect_login(request)
        csv_text = services.export_csv_string(settings.database_path)
        filename = f"taxdue-backup-{_today(settings).isoformat()}.csv"
        return StreamingResponse(
            iter([csv_text]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/import/sample.csv")
    async def sample_csv(request: Request):
        if not is_authenticated(request, settings):
            return _redirect_login(request)
        return StreamingResponse(
            iter([services.sample_csv_string()]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="taxdue-sample.csv"'},
        )

    return app


app = create_app()
