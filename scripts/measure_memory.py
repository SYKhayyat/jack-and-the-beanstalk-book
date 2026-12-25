#!/usr/bin/env python3
"""Measure where this app's memory peaks, in mock mode and for free.

The live site runs on Render's 512 MiB free plan. This script answers "which
step takes the memory" with numbers that can be re-run after a change:

    python -m scripts.measure_memory            # every scenario, one table
    python -m scripts.measure_memory --scenario print

Each scenario runs in its own child process, because the peak that matters
(`ru_maxrss`, or a sampled `/proc/self/statm`) is a high-water mark for the
whole process: measuring two steps in one process would charge the first
step's peak to the second.

Scenarios:

* `startup`   — importing the app and building the container.
* `book`      — one 20-page book (Little Red Riding Hood) plus its About page,
                driven through the real HTTP API with the mock provider, whose
                pictures are real files from `plates/` (about 1 MB, 2388x1791).
* `pdf`       — rebuilding the web PDF of the finished book.
* `print`     — building the print interior and the print cover spread.
* `serve`     — the reader page, the library, every page at screen size and
                the PDF, over the real routes.
* `two_books` — two books rendering at the same time.

Nothing here touches the network or a real API key. `book` writes its sqlite
database and blobs under `--workdir` so the later scenarios measure the same
finished book.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
STORY = "little_red_riding_hood"
CHILD_NAME = "Sarah"
RESULT_PREFIX = "RESULT "

#: Where the real plate files live on this machine. Overridden by PLATES_DIR or
#: --plates. The script only reads them; when none is found it makes one
#: realistic JPEG of the same size and byte weight in the workdir.
_PLATE_CANDIDATES = (
    Path.home() / "projects" / "jack-and-the-beanstalk-book" / "plates",
    ROOT / "plates",
)


def _rss_mb() -> float:
    try:
        statm = Path("/proc/self/statm").read_text(encoding="ascii")
        return int(statm.split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1_048_576
    except (OSError, IndexError, ValueError):
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak / (1_048_576 if sys.platform == "darwin" else 1024)


def _peak_rss_mb() -> float:
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1_048_576 if sys.platform == "darwin" else 1024)


class _PeakSampler:
    """Samples current RSS every 20 ms, so a step's own peak is seen even when
    an earlier step set the process high-water mark."""

    def __init__(self) -> None:
        self.value = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.value = max(self.value, _rss_mb())
            self._stop.wait(0.02)

    def __enter__(self) -> _PeakSampler:
        self.value = _rss_mb()
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=1)


@dataclass(frozen=True)
class Step:
    """One measured step: absolute peak, sampled peak, and what it added."""

    label: str
    seconds: float
    baseline_mb: float
    sampled_peak_mb: float
    high_water_mb: float

    @property
    def added_mb(self) -> float:
        return max(0.0, self.sampled_peak_mb - self.baseline_mb)


class Measurer:
    def __init__(self) -> None:
        self.steps: list[Step] = []

    def step(self, label: str, func: Any) -> Any:
        baseline = _rss_mb()
        started = time.monotonic()
        with _PeakSampler() as sampler:
            result = func()
        self.steps.append(
            Step(
                label=label,
                seconds=time.monotonic() - started,
                baseline_mb=baseline,
                sampled_peak_mb=sampler.value,
                high_water_mb=_peak_rss_mb(),
            )
        )
        return result


# --- realistic pictures ----------------------------------------------------------


def _plate_files(explicit: str | None, workdir: Path) -> list[Path]:
    """The plate JPEGs to draw pages from, or one synthetic realistic stand-in."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get("PLATES_DIR")
    if env:
        candidates.append(Path(env))
    candidates.extend(_PLATE_CANDIDATES)
    for directory in candidates:
        if directory.is_dir():
            files = sorted(
                (p for p in directory.iterdir() if p.suffix.lower() in {".jpg", ".jpeg"}),
                key=lambda p: p.stem,
            )
            if files:
                return files
    synthetic = workdir / "synthetic-plates"
    synthetic.mkdir(parents=True, exist_ok=True)
    made = sorted(synthetic.glob("*.jpg"))
    if made:
        return made
    from PIL import Image, ImageDraw

    for index in range(21):
        image = Image.new("RGB", (2388, 1791), (110, 140, 160))
        draw = ImageDraw.Draw(image)
        for band in range(0, 1791, 8):
            shade = (band * 3 + index * 17) % 200
            draw.rectangle((0, band, 2388, band + 7), fill=(shade, 120, 160 - shade))
        for blob in range(60):
            x = (blob * 197 + index * 53) % 2388
            y = (blob * 311 + index * 29) % 1791
            r = 30 + (blob * 13 + index * 7) % 180
            draw.ellipse((x - r, y - r, x + r, y + r), fill=(90 + blob * 2, 100, 70))
        path = synthetic / f"{index}.jpg"
        image.save(path, format="JPEG", quality=92)
    return sorted(synthetic.glob("*.jpg"))


def _realistic_provider(plates: list[Path]) -> Any:
    """A mock provider that returns real files about the size of plates/."""
    from app.services.image_providers.base import GeneratedImage, ImageProvider, ImageRequest
    from app.services.media import media_type_for

    class PlateProvider(ImageProvider):
        name = "mock"

        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._next = 0

        @property
        def draws_placeholders(self) -> bool:
            # No real model to steer: one attempt per page, as the mock is.
            return True

        def generate(self, request: ImageRequest) -> GeneratedImage:  # noqa: ARG002 - the provider interface
            with self._lock:
                path = plates[self._next % len(plates)]
                self._next += 1
            data = path.read_bytes()
            return GeneratedImage(
                data=data, media_type=media_type_for(data), model="measured-plate"
            )

    return PlateProvider()


def _photo_bytes() -> bytes:
    """A realistic upload: the story's own cover art, or a 640x480 JPEG."""
    cover = ROOT / "app" / "static" / "covers" / STORY / "ava.jpg"
    if cover.is_file():
        return cover.read_bytes()
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (640, 480), "#3f6f8f").save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


# --- app wiring ------------------------------------------------------------------


def _settings_for(storage: Path) -> Any:
    from app.config import Settings

    Settings.model_config["env_file"] = None
    return Settings(
        image_provider="mock",
        app_env="test",
        storage_dir=storage,
        database_url="",
        session_secret="measure-memory-session-secret-0123456789",
        google_client_id="",
        google_client_secret="",
        stripe_secret_key="",
        gemini_api_key="",
        openai_api_key="",
        agnes_api_key="",
        max_generations_per_minute=1000,
        book_page_concurrency=24,
        max_concurrent_generations=24,
    )


def _build_app(workdir: Path, plates: list[Path]) -> Any:
    from app.main import create_app

    storage = workdir / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    settings = _settings_for(storage)
    return create_app(settings, provider=_realistic_provider(plates))


def _client(app: Any) -> Any:
    from fastapi.testclient import TestClient

    client = TestClient(app)
    # A signed-in person, so the library page is measured with books in it.
    from app.services.user_store import User

    app.state.container.user_store.upsert(
        User(sub="memory-measurer", email="m@example.com", name="Measurer")
    )
    codec = app.state.sessions
    token = codec.issue_google(
        sub="memory-measurer", name="Measurer", ttl_seconds=3600, email="m@example.com"
    )
    client.cookies.set("jb_session", token)
    return client


def _start_book(client: Any, name: str) -> str:
    photo = _photo_bytes()
    portrait = client.post(
        "/api/cartoonify",
        files={"photo": ("me.jpg", photo, "image/jpeg")},
        data={"story": STORY, "photo_gender": "girl"},
    )
    portrait.raise_for_status()
    started = client.post(
        "/api/book/start",
        data={
            "story": STORY,
            "generation_id": portrait.json()["generation_id"],
            "child_name": name,
            "about_age": 6,
            "about_title": "a forest ranger",
            "details": "Loves wolves, red boots and pancakes.",
            "dedication": f"For {name}, who is not afraid of the dark.",
            "photo_gender": "girl",
        },
    )
    started.raise_for_status()
    return str(started.json()["book_id"])


def _wait_for(client: Any, book_id: str, timeout: float = 600.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status = dict(client.get(f"/api/book/{book_id}").json())
        if status.get("status") in {"complete", "failed"}:
            break
        time.sleep(0.05)
    if status.get("status") != "complete":
        raise RuntimeError(f"book {book_id} did not finish: {status.get('error', status)}")
    return status


def _book_id_file(workdir: Path) -> Path:
    return workdir / "book_id"


def _existing_book_id(workdir: Path) -> str:
    path = _book_id_file(workdir)
    if not path.is_file():
        raise SystemExit(
            f"No book in {workdir}: run `--scenario book --workdir {workdir}` first."
        )
    return path.read_text(encoding="utf-8").strip()


# --- scenarios -------------------------------------------------------------------


def scenario_startup(workdir: Path, args: argparse.Namespace) -> Measurer:
    m = Measurer()
    import app.main

    m.steps.append(
        Step("import", 0.0, 0.0, _rss_mb(), _peak_rss_mb())
    )
    plates = _plate_files(args.plates, workdir)
    app = _build_app(workdir, plates)
    m.steps[-1] = Step(
        "import + create_app",
        m.steps[-1].seconds,
        0.0,
        _rss_mb(),
        _peak_rss_mb(),
    )
    with _client(app) as client:
        client.get("/healthz")
        m.steps.append(
            Step("after lifespan", 0.0, 0.0, _rss_mb(), _peak_rss_mb())
        )
    return m


def scenario_book(workdir: Path, args: argparse.Namespace) -> Measurer:
    m = Measurer()
    plates = _plate_files(args.plates, workdir)
    app = _build_app(workdir, plates)
    with _client(app) as client:
        m.steps.append(Step("startup+lifespan", 0.0, 0.0, _rss_mb(), _peak_rss_mb()))
        book_id = m.step("start book", lambda: _start_book(client, CHILD_NAME))
        _book_id_file(workdir).write_text(book_id, encoding="utf-8")
        m.step("20 pages + About (finish)", lambda: _wait_for(client, book_id))
    return m


def scenario_two_books(workdir: Path, args: argparse.Namespace) -> Measurer:
    m = Measurer()
    plates = _plate_files(args.plates, workdir)
    app = _build_app(workdir, plates)
    with _client(app) as client:
        m.steps.append(Step("startup+lifespan", 0.0, 0.0, _rss_mb(), _peak_rss_mb()))

        def run_two() -> None:
            ids = [
                _start_book(client, name)
                for name in ("Sarah", "Maya")
            ]
            for book_id in ids:
                _wait_for(client, book_id)

        m.step("two books at once", run_two)
    return m


def scenario_pdf(workdir: Path, args: argparse.Namespace) -> Measurer:
    m = Measurer()
    book_id = _existing_book_id(workdir)
    plates = _plate_files(args.plates, workdir)
    app = _build_app(workdir, plates)
    with _client(app) as client:
        client.get("/healthz")
        m.steps.append(Step("startup+lifespan", 0.0, 0.0, _rss_mb(), _peak_rss_mb()))
        container = app.state.container
        m.step("build web PDF", lambda: container.book_runner.rebuild_pdf(book_id))
    return m


def scenario_print(workdir: Path, args: argparse.Namespace) -> Measurer:
    m = Measurer()
    book_id = _existing_book_id(workdir)
    plates = _plate_files(args.plates, workdir)
    app = _build_app(workdir, plates)
    with _client(app) as client:
        client.get("/healthz")
        m.steps.append(Step("startup+lifespan", 0.0, 0.0, _rss_mb(), _peak_rss_mb()))
        container = app.state.container
        from app.services.print.products import product_for

        record = container.book_store.load_record(book_id)
        assert record is not None
        product = product_for(str(record.book_format), "hardcover")

        def build_interior() -> None:
            interior = container.book_runner.print_interior(book_id, product)
            assert interior is not None
            print(f"interior_bytes={len(interior)}")

        m.step("print interior", build_interior)

        def build_cover() -> None:
            size = product.estimated_cover(24)
            cover = container.book_runner.print_cover(book_id, product, size)
            assert cover is not None
            print(f"cover_bytes={len(cover)}")

        m.step("print cover", build_cover)
    return m


def scenario_serve(workdir: Path, args: argparse.Namespace) -> Measurer:
    m = Measurer()
    book_id = _existing_book_id(workdir)
    plates = _plate_files(args.plates, workdir)
    app = _build_app(workdir, plates)
    with _client(app) as client:
        client.get("/healthz")
        m.steps.append(Step("startup+lifespan", 0.0, 0.0, _rss_mb(), _peak_rss_mb()))

        def reader_and_library() -> None:
            assert client.get(f"/books/{book_id}").status_code == 200
            assert client.get("/library").status_code == 200
            assert client.get("/api/books").status_code == 200

        m.step("reader + library", reader_and_library)

        def page_variants() -> None:
            for number in range(1, 21):
                for width in (800, 1600):
                    response = client.get(
                        f"/book-media/{book_id}/pages/{number}?w={width}"
                    )
                    assert response.status_code == 200, response.status_code

        m.step("20 pages x (800, 1600) screen copies", page_variants)

        def pdf_route() -> None:
            response = client.get(f"/book-media/{book_id}/pdf")
            assert response.status_code == 200
            print(f"pdf_bytes={len(response.content)}")

        m.step("serve PDF", pdf_route)
    return m


SCENARIOS = {
    "startup": scenario_startup,
    "book": scenario_book,
    "pdf": scenario_pdf,
    "print": scenario_print,
    "serve": scenario_serve,
    "two_books": scenario_two_books,
}


# --- runner ----------------------------------------------------------------------


def _run_child(scenario: str, workdir: Path, args: argparse.Namespace) -> dict[str, Any]:
    command = [
        sys.executable,
        "-m",
        "scripts.measure_memory",
        "--scenario",
        scenario,
        "--workdir",
        str(workdir),
        "--_child",
    ]
    if args.plates:
        command += ["--plates", args.plates]
    # The Dockerfile's allocator settings, so these match the deployed container
    # rather than a workstation's default glibc arenas.
    env = os.environ.copy()
    env.setdefault("MALLOC_ARENA_MAX", "2")
    env.setdefault("MALLOC_MMAP_THRESHOLD_", "1048576")
    print(f"\n=== {scenario} ===", flush=True)
    proc = subprocess.run(
        command, cwd=ROOT, check=False, text=True, capture_output=True, env=env
    )
    for line in proc.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            payload = json.loads(line[len(RESULT_PREFIX) :])
            payload["scenario"] = scenario
            return payload
        if line.strip():
            print(f"  {line}", flush=True)
    if proc.stderr.strip():
        print(proc.stderr, file=sys.stderr)
    raise SystemExit(f"scenario {scenario} failed with exit code {proc.returncode}")


def _child_main(scenario: str, workdir: Path, args: argparse.Namespace) -> int:
    started = time.monotonic()
    m = SCENARIOS[scenario](workdir, args)
    payload = {
        "seconds": round(time.monotonic() - started, 2),
        "steps": [
            {
                "label": step.label,
                "seconds": round(step.seconds, 2),
                "baseline_mb": round(step.baseline_mb, 1),
                "sampled_peak_mb": round(step.sampled_peak_mb, 1),
                "high_water_mb": round(step.high_water_mb, 1),
                "added_mb": round(step.added_mb, 1),
            }
            for step in m.steps
        ],
    }
    print(RESULT_PREFIX + json.dumps(payload))
    return 0


def _print_table(results: list[dict[str, Any]]) -> None:
    print("\npeak RSS by scenario (MB; added = sampled peak of the step minus RSS before it)")
    print(f"{'scenario':<10} {'step':<36} {'secs':>6} {'base':>7} {'peak':>7} {'added':>7}")
    for result in results:
        for step in result["steps"]:
            print(
                f"{result['scenario']:<10} {step['label']:<36} "
                f"{step['seconds']:>6.1f} {step['baseline_mb']:>7.1f} "
                f"{step['sampled_peak_mb']:>7.1f} {step['added_mb']:>7.1f}"
            )
        peak = max((s["sampled_peak_mb"] for s in result["steps"]), default=0.0)
        hwm = max((s["high_water_mb"] for s in result["steps"]), default=0.0)
        print(
            f"{result['scenario']:<10} {'TOTAL (scenario peak / high-water)':<36} "
            f"{result['seconds']:>6.1f} {'':>7} {peak:>7.1f} {hwm:>7.1f}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario",
        choices=[*SCENARIOS, "all"],
        default="all",
        help="which scenario to run (default: all, each in its own process)",
    )
    parser.add_argument("--workdir", type=Path, default=None)
    parser.add_argument("--plates", default=None, help="directory of plate JPEGs")
    parser.add_argument("--json", action="store_true", help="also print raw JSON")
    parser.add_argument("--keep", action="store_true", help="keep the temporary workdir")
    parser.add_argument("--_child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args._child:
        assert args.scenario != "all"
        assert args.workdir is not None
        return _child_main(args.scenario, args.workdir, args)

    temp: Path | None = None
    workdir = args.workdir
    if workdir is None:
        temp = Path(tempfile.mkdtemp(prefix="measure-memory-"))
        workdir = temp
    workdir.mkdir(parents=True, exist_ok=True)

    try:
        names = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
        results = [_run_child(name, workdir, args) for name in names]
        _print_table(results)
        if args.json:
            print(json.dumps(results, indent=2))
    finally:
        if temp is not None and not args.keep:
            shutil.rmtree(temp, ignore_errors=True)
        elif temp is not None:
            print(f"workdir kept: {temp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
