"""The OpenRouter provider: OpenAI's model, OpenRouter's request. No network."""

from __future__ import annotations

import base64
import io
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from app.config import Settings
from app.services.image_providers.base import ImageRequest, ProviderError, ProviderUnavailable
from app.services.image_providers.openai_provider import _rate_limit_delay
from app.services.image_providers.openrouter_provider import OpenRouterImageProvider
from app.services.image_providers.registry import build_provider


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, "PNG")
    return buffer.getvalue()


def _request() -> ImageRequest:
    return ImageRequest(
        prompt="a hill",
        reference_images=[_png()],
        reference_media_types=["image/png"],
        aspect_ratio="4:3",
    )


def test_the_request_carries_the_model_size_and_references_as_data_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenRouterImageProvider("or-key")
    sent: dict[str, Any] = {}

    def post(path: str, *, cast_to: object, body: dict[str, Any]) -> object:
        sent.update(body, path=path)
        return {
            "data": [{"b64_json": base64.b64encode(_png()).decode()}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 196, "cost": 0.01},
        }

    monkeypatch.setattr(provider._client, "post", post)
    image = provider.generate(_request())

    assert image.data == _png()
    assert image.usage is not None and image.usage.output_tokens == 196
    assert sent["path"] == "/images"
    assert sent["model"] == "openai/gpt-image-2.5-flare"
    assert sent["size"] == "1152x864"
    assert sent["input_references"][0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert str(provider._client.base_url).startswith("https://openrouter.ai/api/v1")


def test_a_failure_names_openrouter_and_hides_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenRouterImageProvider("or-secret")

    def post(path: str, **_: object) -> object:
        raise RuntimeError("bad header Bearer or-secret")

    monkeypatch.setattr(provider._client, "post", post)
    with pytest.raises(ProviderError) as error:
        provider.generate(_request())
    assert "OpenRouter" in str(error.value) and "or-secret" not in str(error.value)


def test_the_setting_builds_it_and_a_missing_key_says_which() -> None:
    settings = Settings(_env_file=None, image_provider="openrouter", openrouter_api_key="k")
    assert build_provider(settings).name == "openrouter"
    with pytest.raises(ProviderUnavailable, match="OPENROUTER_API_KEY"):
        build_provider(
            Settings(_env_file=None, image_provider="openrouter", openrouter_api_key="")
        )


class _Rejected(Exception):
    def __init__(self, status_code: int, headers: dict[str, str], source: str = "") -> None:
        super().__init__(f"{status_code} {source}")
        self.status_code = status_code
        self.response = SimpleNamespace(headers=headers)
        self.body = {"metadata": {"limit_source": source}}


def test_a_full_in_flight_budget_is_waited_out_but_an_empty_balance_is_not() -> None:
    full = _Rejected(402, {"retry-after": "3"}, "openrouter_in_flight_budget")
    assert _rate_limit_delay(full, 0) == 3
    assert _rate_limit_delay(_Rejected(402, {}, "openrouter_credits"), 0) is None


def test_a_new_account_limit_waits_until_the_reset_time() -> None:
    reset = str(int((time.time() + 30) * 1000))
    wait = _rate_limit_delay(_Rejected(429, {"x-ratelimit-reset": reset}), 0)
    assert wait is not None and 28 < wait <= 30
