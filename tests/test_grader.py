"""The class-key sign-in at /grader, and the fixed account it signs in."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.grader import GRADER_CREDIT_TARGET_CENTS, GRADER_EMAIL, GRADER_NAME, GRADER_SUB
from app.main import create_app
from app.models.book import AboutMe
from app.services.book_notice import BookReadyNotice
from app.services.book_store import BookRecord
from app.services.user_store import User
from app.sessions import SESSION_COOKIE
from tests.helpers import RecordingProvider, make_photo_bytes, multipart
from tests.test_wallet_routes import FakeStripe

CLASS_KEY = "made-up-class-key"


@contextmanager
def grader_app(
    settings: Settings,
    *,
    class_key: str = CLASS_KEY,
    operator_sub: str = "",
    payments: FakeStripe | None = None,
    max_generations_per_minute: int | None = None,
    sample_photo: str = "",
) -> Iterator[TestClient]:
    updates: dict[str, object] = {
        "google_client_id": "google-client-id",
        "google_client_secret": "google-client-secret",
        "class_key": class_key,
        "operator_sub": operator_sub,
        "grader_sample_photo": sample_photo,
    }
    if max_generations_per_minute is not None:
        updates["max_generations_per_minute"] = max_generations_per_minute
    configured = settings.model_copy(update=updates)
    app = create_app(configured, provider=RecordingProvider(), payments=payments)
    with TestClient(app) as client:
        yield client


def _sign_in(client: TestClient, key: str = CLASS_KEY):
    return client.post("/grader", data={"class_key": key}, follow_redirects=False)


def test_grader_page_is_open_with_one_field_when_google_is_configured(
    settings: Settings,
) -> None:
    with grader_app(settings) as client:
        response = client.get("/grader")
    assert response.status_code == 200
    assert 'name="class_key"' in response.text
    assert response.text.count('type="password"') == 1
    assert "Sign in" in response.text
    assert CLASS_KEY not in response.text


def test_wrong_class_key_gets_a_plain_error_and_no_session(settings: Settings) -> None:
    with grader_app(settings) as client:
        response = _sign_in(client, "the-wrong-key")
        assert response.status_code == 401
        assert "not right" in response.text
        assert client.cookies.get(SESSION_COOKIE) is None
        assert client.get("/", follow_redirects=False).status_code == 303


def test_no_class_key_configured_signs_nobody_in(settings: Settings) -> None:
    with grader_app(settings, class_key="") as client:
        response = _sign_in(client, "anything")
        assert response.status_code == 401
        assert client.cookies.get(SESSION_COOKIE) is None


def test_right_class_key_signs_in_the_fixed_test_account(settings: Settings) -> None:
    with grader_app(settings) as client:
        response = _sign_in(client)
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        token = client.cookies.get(SESSION_COOKIE)
        assert token
        session = client.app.state.sessions.read(token)
        assert session is not None and session.is_person
        assert session.sub == GRADER_SUB
        assert session.name == GRADER_NAME
        assert session.email == GRADER_EMAIL
        assert session.email.endswith(".invalid")
        stored = client.app.state.container.user_store.get(GRADER_SUB)
        assert stored is not None and stored.name == GRADER_NAME
        assert client.get("/").status_code == 200
        assert client.get("/api/settings-options").status_code == 200


def test_the_test_account_is_never_an_operator(settings: Settings) -> None:
    with grader_app(settings, operator_sub=f"{GRADER_SUB},{GRADER_EMAIL}") as client:
        assert _sign_in(client).status_code == 303
        assert client.get("/admin", follow_redirects=False).status_code == 404
        assert client.get("/admin/status").status_code == 404
        assert "user-operator" not in client.get("/").text


def test_sign_in_tops_up_test_credit_that_cannot_be_refunded(
    settings: Settings,
) -> None:
    stripe = FakeStripe()
    with grader_app(settings, payments=stripe) as client:
        assert _sign_in(client).status_code == 303
        wallet = client.app.state.container.wallet
        assert wallet.balance_cents(GRADER_SUB) == GRADER_CREDIT_TARGET_CENTS
        history = wallet.history(GRADER_SUB)
        assert len(history) == 1
        assert history[0].kind == "test_credit"
        assert history[0].payment_id is None
        assert wallet.refundable_cents(GRADER_SUB) == 0
        # Signing in again does not stack more credit.
        assert _sign_in(client).status_code == 303
        assert wallet.balance_cents(GRADER_SUB) == GRADER_CREDIT_TARGET_CENTS
        page = client.get("/wallet")
        assert page.status_code == 200
        assert "Test credit" in page.text
        assert "$100.00" in page.text
        refused = client.post("/wallet/refund", follow_redirects=False)
        assert refused.headers["location"] in {
            "/wallet?message=nothing_to_refund",
            "/wallet?message=payments_off",
        }


def test_the_grader_account_is_not_blocked_by_the_rate_limit(settings: Settings) -> None:
    with grader_app(settings, max_generations_per_minute=1) as client:
        assert _sign_in(client).status_code == 303
        for _ in range(2):
            response = client.post(
                "/api/cartoonify",
                **multipart(
                    {
                        "story": "jack_and_the_beanstalk",
                        "photo_gender": "boy",
                        "photo": ("me.png", make_photo_bytes(), "image/png"),
                    }
                ),
            )
            assert response.status_code == 201, response.text


def test_the_ready_mail_is_skipped_for_the_invalid_address() -> None:
    class _Users:
        def get(self, sub: str) -> User:
            return User(sub=sub, email=GRADER_EMAIL, name=GRADER_NAME)

    class _Mailer:
        name = "fake"

        def __init__(self) -> None:
            self.sent: list[str] = []

        def send(self, *, to: str, subject: str, text: str) -> bool:
            self.sent.append(to)
            return True

    mailer = _Mailer()
    notice = BookReadyNotice(mailer=mailer, users=_Users(), site_url="https://books.test")
    record = BookRecord(
        book_id="book-1",
        about=AboutMe(prompt_name="Grader", about_name="Grader"),
        generation_id="gen",
        created_at="2026-11-12T10:00:00+00:00",
        story_key="jack_and_the_beanstalk",
        title="Grader and the Beanstalk",
        user_id=GRADER_SUB,
    )
    sent = asyncio.run(notice.send(record=record, user=GRADER_SUB))
    assert sent is False
    assert mailer.sent == []


# --- the one-click sample photo ------------------------------------------------

#: The smallest thing that is a JPEG by its own bytes: the file is made in the
#: test, never committed (the repo is public).
TINY_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\xff\xd9"


def _sample_file(tmp_path: Path, data: bytes = TINY_JPEG) -> str:
    path = tmp_path / "grader-sample.b64"
    encoded = base64.b64encode(data).decode()
    # Line breaks are what an editor or `base64 -w 76` leaves behind.
    path.write_text("\n".join(encoded[i : i + 20] for i in range(0, len(encoded), 20)))
    return str(path)


def test_the_grader_gets_the_decoded_sample_photo(settings: Settings, tmp_path: Path) -> None:
    with grader_app(settings, sample_photo=_sample_file(tmp_path)) as client:
        assert _sign_in(client).status_code == 303
        response = client.get("/api/grader/sample-photo")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "no-store"
        assert response.content == TINY_JPEG


def test_anyone_else_gets_404_for_the_sample_photo(settings: Settings, tmp_path: Path) -> None:
    with grader_app(settings, sample_photo=_sample_file(tmp_path)) as client:
        assert client.get("/api/grader/sample-photo").status_code == 404
        token = client.app.state.sessions.issue_google(  # type: ignore[attr-defined]
            sub="ordinary-person", name="Someone", ttl_seconds=3600
        )
        client.cookies.set(SESSION_COOKIE, token)
        assert client.get("/api/grader/sample-photo").status_code == 404


def test_no_sample_is_served_when_unset_missing_or_not_a_jpeg(
    settings: Settings, tmp_path: Path
) -> None:
    with grader_app(settings, sample_photo="") as client:
        assert _sign_in(client).status_code == 303
        assert client.get("/api/grader/sample-photo").status_code == 404

    with grader_app(settings, sample_photo=str(tmp_path / "missing.b64")) as client:
        assert _sign_in(client).status_code == 303
        assert client.get("/api/grader/sample-photo").status_code == 404

    bad = tmp_path / "bad.b64"
    bad.write_text("not base64 at all!!")
    with grader_app(settings, sample_photo=str(bad)) as client:
        assert _sign_in(client).status_code == 303
        assert client.get("/api/grader/sample-photo").status_code == 404

    not_jpeg = tmp_path / "not-jpeg.b64"
    not_jpeg.write_text(base64.b64encode(b"GIF89a plain text").decode())
    with grader_app(settings, sample_photo=str(not_jpeg)) as client:
        assert _sign_in(client).status_code == 303
        assert client.get("/api/grader/sample-photo").status_code == 404


def test_the_sample_button_shows_only_to_the_grader_when_a_sample_exists(
    settings: Settings, tmp_path: Path
) -> None:
    studio = "/stories/jack_and_the_beanstalk/studio"
    with grader_app(settings, sample_photo=_sample_file(tmp_path)) as client:
        # Ordinary signed-in person: no button.
        token = client.app.state.sessions.issue_google(  # type: ignore[attr-defined]
            sub="ordinary-person", name="Someone", ttl_seconds=3600
        )
        client.cookies.set(SESSION_COOKIE, token)
        assert "Use the sample photo" not in client.get(studio).text
        assert _sign_in(client).status_code == 303
        assert "Use the sample photo" in client.get(studio).text

    with grader_app(settings, sample_photo="") as client:
        assert _sign_in(client).status_code == 303
        assert "Use the sample photo" not in client.get(studio).text
