"""The class-key sign-in: one field, one fixed test account.

The page is open even when Google sign-in is configured, because the class's
reviewer cannot use Google. The key is read from `CLASS_KEY`; without it the
route signs nobody in, and the key itself is never rendered or logged.
"""

from __future__ import annotations

import hmac
import logging

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.grader import (
    GRADER_CREDIT_TARGET_CENTS,
    GRADER_EMAIL,
    GRADER_NAME,
    GRADER_SUB,
    is_grader_session,
    sample_photo_bytes,
)
from app.routes.auth import CurrentSessionDep, SessionsDep, UserStoreDep
from app.services.user_store import User
from app.sessions import SESSION_COOKIE

__all__ = ["router"]

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])

_CLASS_KEY_ERROR = "That class key is not right."


@router.get("/grader", response_class=HTMLResponse)
def grader_page(request: Request) -> Response:
    """Show the one-field class-key form."""
    return _render(request, "")


@router.post("/grader", response_class=HTMLResponse)
def grader_submit(
    request: Request,
    sessions: SessionsDep,
    users: UserStoreDep,
    class_key: str = Form(default=""),
) -> Response:
    """Sign the visitor in as the fixed test account when the class key matches."""
    settings = request.app.state.settings
    expected = settings.class_key
    if not expected or not hmac.compare_digest(class_key.encode(), expected.encode()):
        logger.info("grader.login_failed")
        return _render(request, _CLASS_KEY_ERROR, status_code=401)

    user = users.upsert(
        User(
            sub=GRADER_SUB,
            email=GRADER_EMAIL,
            name=GRADER_NAME,
            picture="",
        )
    )
    container = request.app.state.container
    if container.payments is not None:
        container.wallet.ensure_test_credit(user.sub, target_cents=GRADER_CREDIT_TARGET_CENTS)

    gate = request.app.state.gate
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        sessions.issue_google(
            sub=user.sub,
            name=user.name or GRADER_NAME,
            email=user.email,
            ttl_seconds=gate.session_max_age_seconds,
        ),
        max_age=gate.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.is_production,
        path="/",
    )
    logger.info("grader.login_ok sub=%s", user.sub)
    return response


@router.get("/api/grader/sample-photo")
def sample_photo(request: Request, session: CurrentSessionDep) -> Response:
    """The private sample JPEG, only for the AI Grader session.

    Everyone else, and any deployment without a usable sample file, gets 404.
    """
    if not is_grader_session(session):
        raise HTTPException(status_code=404, detail="No sample photo.")
    data = sample_photo_bytes(request.app.state.settings)
    if data is None:
        raise HTTPException(status_code=404, detail="No sample photo.")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


def _render(request: Request, error: str, *, status_code: int = 200) -> Response:
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="grader.html",
        context={"error": error},
        status_code=status_code,
    )
