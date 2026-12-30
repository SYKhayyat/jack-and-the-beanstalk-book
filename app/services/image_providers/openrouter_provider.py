"""OpenRouter image provider: OpenAI's image models, bought through OpenRouter.

The model, the sizes, the references and the prompt are the OpenAI provider's;
only the request differs. OpenRouter takes JSON at `POST /api/v1/images` with the
references as data URLs, and bills from OpenRouter credit. It exists because an
OpenAI account caps images per minute well below what one book needs.
"""

from __future__ import annotations

import base64
import io
from types import SimpleNamespace

from app.services.image_providers.base import ProviderUnavailable
from app.services.image_providers.openai_provider import OpenAIImageProvider

__all__ = ["OpenRouterImageProvider"]

_MEDIA_TYPE_BY_EXTENSION = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


class OpenRouterImageProvider(OpenAIImageProvider):
    """OpenAI image models served by OpenRouter."""

    name = "openrouter"
    label = "OpenRouter"
    base_url = "https://openrouter.ai/api/v1"
    #: A small balance may only hold a few pictures in flight, so a whole book
    #: takes several rounds of waiting.
    rate_limit_retries = 10

    def __init__(self, api_key: str, **options: object) -> None:
        if not api_key.strip():
            raise ProviderUnavailable(
                "OPENROUTER_API_KEY is not set. Create a key at "
                "https://openrouter.ai/settings/keys and add it to your environment."
            )
        super().__init__(api_key, **options)  # type: ignore[arg-type]

    def _send(self, references: list[io.BytesIO], prompt: str, size: str, n: int) -> object:
        response = self._client.post(
            "/images",
            cast_to=object,
            body={
                "model": f"openai/{self._model}",
                "prompt": prompt,
                "size": size,
                "quality": self._quality,
                "output_format": "png",
                "n": n,
                "input_references": [_reference(stream) for stream in references],
            },
        )
        return _as_openai_response(response)


def _reference(stream: io.BytesIO) -> dict[str, object]:
    extension = stream.name.rpartition(".")[2]
    encoded = base64.b64encode(stream.getvalue()).decode("ascii")
    url = f"data:{_MEDIA_TYPE_BY_EXTENSION.get(extension, 'image/png')};base64,{encoded}"
    return {"type": "image_url", "image_url": {"url": url}}


def _as_openai_response(body: object) -> object:
    """OpenRouter's JSON in the shape the OpenAI provider reads.

    Its usage gives one input total, which is counted at the image rate, so
    the cost estimate may run high and never low.
    """
    body = body if isinstance(body, dict) else {}
    usage = body.get("usage") or {}
    return SimpleNamespace(
        data=[
            SimpleNamespace(b64_json=item.get("b64_json"), url=item.get("url"))
            for item in body.get("data") or []
        ],
        usage=SimpleNamespace(
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
        ),
    )
