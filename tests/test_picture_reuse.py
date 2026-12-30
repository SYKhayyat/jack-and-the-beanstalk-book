"""The same photo does not pay the model twice: earlier books are the cache."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.services.image_providers.base import GeneratedImage, ImageRequest
from app.services.image_providers.mock import MockImageProvider
from tests import test_child_profile
from tests.helpers import make_photo_bytes
from tests.test_book_api import wait_for_book
from tests.test_child_profile import _sign_in, _site

STORY = "jack_and_the_beanstalk"
PHOTO = make_photo_bytes()


class _Counting(MockImageProvider):
    """The mock's pictures pass review; a best-effort picture is never reused."""

    def __init__(self) -> None:
        self.requests: list[ImageRequest] = []

    def generate(self, request: ImageRequest) -> GeneratedImage:
        self.requests.append(request)
        return super().generate(request)


@pytest.fixture(autouse=True)
def _passing_pictures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_child_profile, "RecordingProvider", _Counting)


def _portrait(client: TestClient, photo: bytes = PHOTO, **fields: Any) -> dict[str, Any]:
    response = client.post(
        "/api/cartoonify",
        files={"photo": ("me.png", photo, "image/png")},
        data={"story": STORY, "photo_gender": "girl", **fields},
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def _book(client: TestClient, portrait: dict[str, Any], name: str = "Noa") -> str:
    response = client.post(
        "/api/book/start",
        data={"story": STORY, "generation_id": portrait["generation_id"], "child_name": name},
    )
    assert response.status_code == 201, response.text
    book_id = str(response.json()["book_id"])
    status = wait_for_book(client, book_id, seconds=120)
    assert status["status"] == "complete", status
    return book_id


def test_the_same_photo_gets_its_portrait_and_pages_back(
    tmp_path: Path, seeded_template: Path
) -> None:
    with _site(tmp_path, seeded_template) as (client, provider):
        _sign_in(client, "parent")
        _book(client, _portrait(client))
        drawn = len(provider.requests)

        again = _portrait(client)
        assert again["reused"] is True
        assert again["provider_call_count"] == 0
        second = _book(client, again)

        assert len(provider.requests) == drawn
        assert client.get(f"/api/book/{second}").json()["status"] == "complete"


def test_asking_for_another_drawing_draws_one(tmp_path: Path, seeded_template: Path) -> None:
    with _site(tmp_path, seeded_template) as (client, provider):
        _sign_in(client, "parent")
        _book(client, _portrait(client))
        drawn = len(provider.requests)

        assert "reused" not in _portrait(client, fresh="true")
        assert len(provider.requests) == drawn + 1


def test_another_photo_is_drawn_anew(tmp_path: Path, seeded_template: Path) -> None:
    with _site(tmp_path, seeded_template) as (client, provider):
        _sign_in(client, "parent")
        _book(client, _portrait(client))
        drawn = len(provider.requests)

        assert "reused" not in _portrait(client, make_photo_bytes(size=(640, 800)))
        assert len(provider.requests) == drawn + 1


def test_another_account_with_the_same_photo_gets_the_pictures(
    tmp_path: Path, seeded_template: Path
) -> None:
    with _site(tmp_path, seeded_template) as (client, provider):
        _sign_in(client, "parent")
        _book(client, _portrait(client))
        drawn = len(provider.requests)

        _sign_in(client, "grandparent")
        again = _portrait(client)
        assert again["reused"] is True
        _book(client, again)
        assert len(provider.requests) == drawn


def test_another_name_keeps_every_picture(tmp_path: Path, seeded_template: Path) -> None:
    with _site(tmp_path, seeded_template) as (client, provider):
        _sign_in(client, "parent")
        _book(client, _portrait(client))
        drawn = len(provider.requests)

        _book(client, _portrait(client), name="Shai")
        assert len(provider.requests) == drawn


def test_another_child_redraws_only_the_pages_with_the_child(
    tmp_path: Path, seeded_template: Path
) -> None:
    with _site(tmp_path, seeded_template) as (client, provider):
        _sign_in(client, "parent")
        _book(client, _portrait(client))
        first = len(provider.requests)

        other = _portrait(client, make_photo_bytes(size=(640, 800), colour="#0a5aa0"))
        _book(client, other)
        assert len(provider.requests) - first < first


def test_a_deleted_book_is_no_longer_reused(tmp_path: Path, seeded_template: Path) -> None:
    with _site(tmp_path, seeded_template) as (client, _):
        _sign_in(client, "parent")
        book_id = _book(client, _portrait(client))
        assert client.delete(f"/api/book/{book_id}").status_code in (200, 204)

        assert "reused" not in _portrait(client)
