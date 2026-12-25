"""Plain test helpers, kept out of conftest so tests can import them normally."""

from __future__ import annotations

import io
import os
import shutil
from functools import lru_cache
from pathlib import Path

from PIL import Image
from sqlalchemy.engine import Engine

from app.books import SEEDS
from app.config import Settings
from app.models.story import StoryEdition
from app.services.image_providers.base import (
    GeneratedImage,
    ImageProvider,
    ImageRequest,
)
from app.services.template_store import TemplateStore, seed_edition


def make_photo_bytes(size: tuple[int, int] = (640, 480), colour: str = "#3f6f8f") -> bytes:
    """A tiny but genuine PNG, standing in for a user's upload."""
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, format="PNG")
    return buffer.getvalue()


def make_noisy_photo_bytes(size: tuple[int, int] = (1200, 1200)) -> bytes:
    """A large PNG that resists compression, for exercising upload limits.

    A flat-colour image compresses to a few kilobytes, so repeating one cannot
    stand in for a file that genuinely exceeds a size cap.
    """
    image = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@lru_cache(maxsize=64)
def scene_png_bytes(size: tuple[int, int] = (640, 480), seed: int = 0) -> bytes:
    """A picture that passes tier 1: the right shape, not flat, not a grid.

    The stand-in for a real page from a provider that is not a placeholder,
    so a test about something else is not redrawn three times because its fake
    page was a blank frame. Soft blobs on a gradient: no straight seams.
    Cached: painting one takes ~80 ms, and a book asks for one per page.
    """
    import random

    from PIL import ImageDraw, ImageFilter

    rng = random.Random(seed)
    image = Image.new("RGB", size, (90, 140, 110))
    draw = ImageDraw.Draw(image)
    for _ in range(40):
        x, y = rng.randrange(size[0]), rng.randrange(size[1])
        r = rng.randrange(20, 90)
        colour = tuple(rng.randrange(40, 220) for _ in range(3))
        draw.ellipse((x - r, y - r, x + r, y + r), fill=colour)
    image = image.filter(ImageFilter.GaussianBlur(6))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def tiny_png_bytes(size: tuple[int, int] = (8, 8), colour: str = "#2f7d4f") -> bytes:
    """The smallest valid PNG, used as canned provider output."""
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, format="PNG")
    return buffer.getvalue()


class RecordingProvider(ImageProvider):
    """Records every request so tests can assert on prompts and references."""

    name = "recording"

    @property
    def draws_placeholders(self) -> bool:
        return True

    def __init__(self, image: bytes | None = None) -> None:
        self.requests: list[ImageRequest] = []
        self._image = image or tiny_png_bytes()

    def generate(self, request: ImageRequest) -> GeneratedImage:
        self.requests.append(request)
        return GeneratedImage(data=self._image, media_type="image/png", model="recording-v1")


class StubProvider(ImageProvider):
    """Returns a fixed, possibly degenerate, result. For failure-path tests."""

    name = "stub"

    @property
    def draws_placeholders(self) -> bool:
        return True

    def __init__(self, data: bytes, model: str = "stub-v1") -> None:
        self._data = data
        self._model = model
        self.calls = 0

    def generate(self, request: ImageRequest) -> GeneratedImage:
        self.calls += 1
        return GeneratedImage(data=self._data, media_type="image/png", model=self._model)


def multipart(form: dict[str, object]) -> dict[str, dict[str, object]]:
    """Split a form spec into httpx's `data` and `files` keyword arguments.

    A tuple value means "a file"; everything else is a plain form field. Without
    this split httpx would send every value as a file part, and FastAPI would
    reject the scalar fields.
    """
    files = {key: value for key, value in form.items() if isinstance(value, tuple)}
    data = {key: value for key, value in form.items() if not isinstance(value, tuple)}
    return {"files": files, "data": data}


# --- stories ---------------------------------------------------------------------

JACK_KEY = "jack_and_the_beanstalk"
RED_KEY = "little_red_riding_hood"


def edition_for(story_key: str) -> StoryEdition:
    """A story's edition straight from its seed: what a new book would hold.

    Built by the same constructor the database path uses, so a prompt or page
    test sees exactly the words and looks a book of that story is made from.
    """
    return _seed_editions()[story_key]


def jack() -> StoryEdition:
    return edition_for(JACK_KEY)


def red() -> StoryEdition:
    return edition_for(RED_KEY)


@lru_cache(maxsize=1)
def _seed_editions() -> dict[str, StoryEdition]:
    return {seed.key: seed_edition(seed) for seed in SEEDS}


def stored_edition(engine: Engine, story_key: str = JACK_KEY) -> StoryEdition:
    """The edition a new book would pin, read from a seeded database."""
    store = TemplateStore(engine)
    store.seed(SEEDS)
    return store.edition_for_new_book(story_key)


#: Keyed by database URL, never by `id(engine)`: every test has its own file,
#: and an id is reused as soon as an old engine is garbage-collected.
_STORED: dict[str, dict[str, StoryEdition]] = {}


def edition_in(store: object, story_key: str = JACK_KEY) -> StoryEdition:
    """The stored edition a book saved through `store` pins (seeding once per database)."""
    engine: Engine = store._engine  # type: ignore[attr-defined]
    per_engine = _STORED.setdefault(engine.url.render_as_string(hide_password=False), {})
    if story_key not in per_engine:
        per_engine[story_key] = stored_edition(engine, story_key)
    return per_engine[story_key]


def isolated_settings(root: Path, seeded_template: Path) -> Settings:
    """Isolated settings under `root`: a throwaway storage dir and its own database.

    `DATABASE_URL` stays empty on purpose — that is local development's real
    configuration — so every test boots the SQLite path the app ships with.
    """
    storage = root / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(seeded_template, storage / "app.sqlite3")
    return Settings(
        image_provider="mock",  # type: ignore[arg-type]
        gemini_api_key="",
        app_env="test",
        storage_dir=storage,
        # A 20-page book plus a portrait, a cover and an edit is more than the
        # production brake's 30 calls a minute; tests must not wait for it.
        max_generations_per_minute=1000,
        # A stable signing key, as every real deployment has: without one the
        # studio refuses to mint share links (A10).
        session_secret="test-session-secret",
        # The book deadline, the redraw time limit and the backup call race the
        # clock: a loaded test machine would change which pictures are drawn.
        # Their own tests turn them on (tests/test_deadline_and_backup.py,
        # tests/test_redraw_limit.py).
        book_deadline_seconds=0,
        redraw_min_seconds=0,
        backup_call_seconds=0,
    )
