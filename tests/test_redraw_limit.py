"""The redraw time limit: scaled by how bad the kept picture is (A1).

A redraw is allowed `(100 - score) * weight` seconds from the kept attempt's
score and worst fault. Below the minimum it is not started; a severe fault and
an owner-requested redraw always get at least the minimum; a redraw that runs
out of time keeps the best picture, and the model call still in flight keeps
its gate slot until its thread really ends.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from sqlalchemy import select

from app.db import ApiCallRow
from app.services.concurrency import ConcurrencyGate
from app.services.costs import CallPrice, CostLedger, MeteredProvider
from app.services.image_providers.base import (
    GeneratedImage,
    ImageProvider,
    ImageRequest,
)
from app.services.page_attempts import AttemptHooks, _redraw_allowance
from app.services.reviewer import (
    FAULTS,
    MEDIUM_FAULTS,
    SEVERE_FAULTS,
    SMALL_FAULTS,
)
from tests.test_review_loop import (
    ScriptedReviewer,
    _as_jpeg,
    artwork,
    attempt_loop,
    grain,
    runner_with,
    said,
)


def _hooks(**overrides: Any) -> AttemptHooks:
    """Hooks carrying only what the allowance arithmetic asks for."""
    defaults: dict[str, Any] = {
        "attempts": 3,
        "provider_name": "test",
        "draws_on_plate": False,
        "retry_budget_spent": None,
        "locate_figures": None,
        "prepare": None,
        "judge": None,
    }
    defaults.update(overrides)
    return AttemptHooks(**defaults)


def _allowance(
    score: int, faults: list[str], *, requested: bool = False, **overrides: Any
) -> float | None:
    verdict = {"score": score, "faults": faults}
    return _redraw_allowance(_hooks(**overrides), verdict, requested=requested)


def test_every_fault_is_in_exactly_one_severity_set() -> None:
    sets = (SEVERE_FAULTS, MEDIUM_FAULTS, SMALL_FAULTS)
    assert set(FAULTS) == set().union(*sets)
    for index, first in enumerate(sets):
        for second in sets[index + 1 :]:
            assert first.isdisjoint(second)
    for name in FAULTS:
        assert sum(name in membership for membership in sets) == 1


@pytest.mark.parametrize(
    ("fault", "weight"),
    [("deformed", 1.0), ("likeness", 0.6), ("missing_item", 0.3)],
)
def test_each_severity_scales_the_allowance(fault: str, weight: float) -> None:
    assert _allowance(50, [fault]) == pytest.approx(50 * weight)


def test_a_score_only_failure_is_medium_and_an_unknown_fault_is_severe() -> None:
    assert _allowance(50, []) == pytest.approx(30)
    # Tier 1's mechanical faults are not in FAULTS and count as severe.
    assert _allowance(50, ["blank"]) == pytest.approx(50)


def test_a_severe_fault_always_gets_at_least_the_minimum() -> None:
    assert _allowance(95, ["face_obscured"]) == pytest.approx(15)
    # A medium fault at the same score is not floored: it is below the minimum.
    assert _allowance(95, ["likeness"]) == pytest.approx(3)


def test_a_requested_redraw_always_gets_at_least_the_minimum() -> None:
    assert _allowance(99, ["other"], requested=True) == pytest.approx(15)
    assert _allowance(99, [], requested=True) == pytest.approx(15)


def test_a_redraw_below_the_minimum_is_not_started(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runner = runner_with(ScriptedReviewer(answers=[said(False, 90, ("likeness",))]))
    with caplog.at_level(logging.INFO, logger="app.services.book_runner"):
        result, draw, _images = attempt_loop(runner)

    assert draw.calls == 1
    assert result.verdicts[-1]["redraw_not_worth_it"] is True
    assert any("why=redraw_not_worth_it" in r.getMessage() for r in caplog.records)


def test_a_severe_fault_is_redrawn_even_below_the_minimum() -> None:
    reviewer = ScriptedReviewer(answers=[said(False, 95, ("face_obscured",)), said(True, 95)])
    result, draw, _images = attempt_loop(runner_with(reviewer))

    assert draw.calls == 2
    assert not any(v.get("redraw_not_worth_it") for v in result.verdicts)


def test_an_owner_requested_redraw_is_not_skipped() -> None:
    reviewer = ScriptedReviewer(answers=[said(False, 99, ("missing_item",)), said(True, 99)])
    result, draw, _images = attempt_loop(runner_with(reviewer), requested=("missing_item",))

    assert draw.calls == 2
    assert not any(v.get("redraw_not_worth_it") for v in result.verdicts)


def test_zero_min_seconds_turns_the_limit_off() -> None:
    reviewer = ScriptedReviewer(answers=[said(False, 90, ("likeness",))] * 3)
    runner = runner_with(reviewer)
    runner._redraw_min_seconds = 0
    result, draw, _images = attempt_loop(runner)

    assert draw.calls == 3
    assert not any(
        verdict.get("redraw_not_worth_it") or verdict.get("redraw_timed_out")
        for verdict in result.verdicts
    )


async def _free_slots(gate: ConcurrencyGate) -> int:
    taken = []
    while (slot := await gate.try_take()) is not None:
        taken.append(slot)
    for slot in taken:
        slot.release()
    return len(taken)


async def _until(condition: Any) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


def test_a_timed_out_redraw_keeps_the_best_picture_and_returns_the_slot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    first_image = _as_jpeg(grain(seed=31))
    second_image = _as_jpeg(grain(seed=32))
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    runner = runner_with(ScriptedReviewer(answers=[said(False, 100, ("deformed",))]))
    # The allowance is the minimum (score 100 severe), kept short for the test.
    runner._redraw_min_seconds = 0.15
    runner._gate = ConcurrencyGate(1)
    runner._call_pool = ThreadPoolExecutor(max_workers=1)
    runner._page_timeout = 10
    runner._backup_after = 0

    async def draw(prompt: str, mend: GeneratedImage | None) -> GeneratedImage:
        calls["n"] += 1
        if calls["n"] == 1:
            return GeneratedImage(data=first_image, media_type="image/jpeg", model="m")

        def work() -> GeneratedImage:
            started.set()
            release.wait(5)
            return GeneratedImage(data=second_image, media_type="image/jpeg", model="m")

        return await runner._on_worker_thread_with_slot(work)

    async def scenario() -> Any:
        result = await runner._draw_until_pass(
            book_id="book",
            page_number=5,
            user="-",
            page_title="the kitchen",
            story_line="the mother sends Jack to market",
            cast_note="Only these people may be in the picture: the child.",
            star_in_picture=True,
            plate=None,
            artwork=artwork(),
            draw=draw,
            prompt_for=lambda *_: "draw it",
        )
        assert started.wait(1)
        # The call is still on its thread, so it still holds the one slot.
        assert await _free_slots(runner._gate) == 0
        release.set()
        await _until(lambda: runner._gate._semaphore()._value == 1)  # type: ignore[attr-defined]
        return result

    try:
        with caplog.at_level(logging.INFO, logger="app.services.book_runner"):
            result = asyncio.run(scenario())
    finally:
        release.set()
        runner._call_pool.shutdown(wait=True)

    assert calls["n"] == 2
    assert result.chosen == 1
    assert result.image == first_image, "the best picture already in hand is kept"
    assert len(result.verdicts) == 1
    assert result.verdicts[-1]["redraw_timed_out"] is True
    assert result.best_effort is True
    assert any("book.redraw_timed_out" in r.getMessage() for r in caplog.records)


def test_a_timed_out_call_is_still_recorded_in_the_cost_ledger(engine: Any) -> None:
    first_image = _as_jpeg(grain(seed=41))
    release = threading.Event()
    calls = {"n": 0}

    class _Slow(ImageProvider):
        name = "slow"

        def generate(self, request: ImageRequest) -> GeneratedImage:
            release.wait(5)
            return GeneratedImage(data=first_image, media_type="image/jpeg", model="m")

    runner = runner_with(ScriptedReviewer(answers=[said(False, 100, ("deformed",))]))
    runner._redraw_min_seconds = 0.1
    runner._gate = ConcurrencyGate(1)
    runner._call_pool = ThreadPoolExecutor(max_workers=1)
    runner._page_timeout = 10
    runner._backup_after = 0
    metered = MeteredProvider(_Slow(), CostLedger(engine), CallPrice(usd=0.02, model="m"))

    async def draw(prompt: str, mend: GeneratedImage | None) -> GeneratedImage:
        calls["n"] += 1
        if calls["n"] == 1:
            return GeneratedImage(data=first_image, media_type="image/jpeg", model="m")

        def work() -> GeneratedImage:
            return metered.generate(ImageRequest(prompt=prompt))

        return await runner._on_worker_thread_with_slot(work)

    async def scenario() -> None:
        await runner._draw_until_pass(
            book_id="book",
            page_number=5,
            user="-",
            page_title="the kitchen",
            story_line="the mother sends Jack to market",
            cast_note="Only these people may be in the picture: the child.",
            star_in_picture=True,
            plate=None,
            artwork=artwork(),
            draw=draw,
            prompt_for=lambda *_: "draw it",
        )
        release.set()
        await _until(lambda: runner._gate._semaphore()._value == 1)  # type: ignore[attr-defined]

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        runner._call_pool.shutdown(wait=True)

    with engine.connect() as conn:
        (row,) = conn.execute(select(ApiCallRow)).all()
    assert (row.book_id, row.page_number, row.attempt, row.ok) == (
        "book",
        5,
        2,
        True,
    )
    assert row.cost_microusd == 20_000
