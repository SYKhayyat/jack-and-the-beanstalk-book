"""JSON API: the settings catalogue and the book's portrait pass."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from enum import StrEnum
from typing import Annotated, TypeVar
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status

from app.dependencies import ContainerDep
from app.errors import (
    GenerationRateLimited,
    GenerationTimeout,
    InvalidSettings,
    PaymentRequired,
    ServerBusy,
    WorkPaused,
)
from app.grader import is_grader_session
from app.models import (
    REJECTION_LABELS,
    ApparentAge,
    AspectRatio,
    CartoonSettings,
    CartoonStyle,
    CharacterGender,
    Expression,
    HairColour,
    HairStyle,
    LikenessStrength,
    Outfit,
    PhotoGender,
    PortraitBackground,
    RejectionFeedback,
    RejectionReason,
    SkinTone,
    StoryEdition,
)
from app.models.labels import choices_for
from app.moderation import name_issue
from app.routes.auth import CurrentSessionDep
from app.routes.book_access import new_book_edition
from app.routes.book_access import user_id as _user_id
from app.routes.settings_form import cartoon_settings_from_form
from app.services.concurrency import GateTimeout
from app.services.images import InvalidImage, decode_upload
from app.services.media import media_type_for
from app.services.pipeline import UnknownGeneration
from app.services.prompts import build_cartoon_prompt, build_cast_portrait_prompt
from app.services.reuse import portrait_from_a_book
from app.services.storage import Draft, candidate_url, draft_urls
from app.services.story_settings import story_rules
from app.services.switches import SWITCH_NEW_BOOKS
from app.services.wallet import InsufficientFunds, format_cents

SettingsDep = Annotated[CartoonSettings, Depends(cartoon_settings_from_form)]

_T = TypeVar("_T")

__all__ = ["router"]


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["api"])


@router.get("/name-check")
def check_name(name: str = "") -> dict[str, str | None]:
    """Why this name cannot be printed, asked before anything is paid for.

    A blank name is fine: the book uses the story's own. The book's start and
    the print order check again, so this is the early word, not the only one.
    """
    issue = name_issue(name) if name.strip() else None
    return {"issue": issue.message if issue else None}


@router.get("/settings-options")
def list_settings_options() -> dict[str, object]:
    """Every enum the UI may offer, plus the default settings object."""
    return {
        "cartoon_style": _options(CartoonStyle),
        "aspect_ratio": _options(AspectRatio),
        "apparent_age": _options(ApparentAge),
        "character_gender": _options(CharacterGender),
        "photo_gender": _options(PhotoGender),
        "skin_tone": _options(SkinTone),
        "likeness_strength": _options(LikenessStrength),
        "portrait_background": _options(PortraitBackground),
        "outfit": _options(Outfit),
        "hair_style": _options(HairStyle),
        "hair_color": _options(HairColour),
        "expression": _options(Expression),
        "rejection_reasons": [
            {"value": reason.value, "label": REJECTION_LABELS[reason]}
            for reason in RejectionReason
        ],
        "defaults": CartoonSettings().model_dump(mode="json"),
        "limits": {"cartoon_intensity": {"min": 1, "max": 10}},
    }


@router.post("/cartoonify", status_code=status.HTTP_201_CREATED)
async def cartoonify(
    request: Request,
    container: ContainerDep,
    settings: SettingsDep,
    session: CurrentSessionDep,
    photo: UploadFile = File(..., description="A photo of a person. JPEG, PNG or WEBP."),
    story: str = Form(
        ..., description="The story the portrait is for, e.g. `jack_and_the_beanstalk`."
    ),
    character: str = Form(
        "",
        description=(
            "Optional photoable cast key of the story (mother, old_man, giant; "
            "mother, grandmother, woodcutter) when this photo is a book "
            "character rather than the star. The portrait is then drawn as "
            "that character. A character who cannot be photographed is refused."
        ),
    ),
    # Wire name is the singular "reason" because that is what each chip checkbox
    # in the form is called; it simply repeats. Aliased so the Python side can
    # read as a plural without the two drifting apart.
    reasons: Annotated[list[str] | None, Form(alias="reason")] = None,
    fresh: bool = Form(
        False, description="Draw a new take even when a saved book has this photo's portrait."
    ),
) -> dict[str, object]:
    """Turn the upload into a cartoon portrait and stop there.

    This is the book's portrait pass: the user sees and judges the likeness
    before the book pages (the expensive part) are rendered. Re-calling this
    with tweaked settings is one call; starting the book is what costs the
    page calls. The optional `reason` fields carry the review stage's
    closed-set feedback as prompt corrections — no free text ever arrives
    here, so nothing the visitor writes can reach a prompt.

    A photo one of the account's saved books was already made from, with the
    same look, gets that book's portrait back: nothing is drawn or charged.
    Ticked fixes or `fresh` ask for a new drawing.
    """
    # The operator's stop button (Idea 10) is the first thing asked: nothing
    # is read, drawn or charged while new work is paused.
    await _refuse_if_paused(container, "A new portrait")
    # The story, and a character slot that cannot have a face, are refused
    # before the upload is even read, so a wolf photo can never be billed — nor
    # a portrait for a story the operator has not opened yet. Empty means the
    # star.
    edition = await asyncio.to_thread(new_book_edition, container, story)
    cast_key = character.strip()
    if cast_key and not edition.can_photograph(cast_key):
        raise InvalidSettings(
            f"There is no character slot for {cast_key!r} — it cannot be given a photo."
        )
    # What the story decides (its one style, its costume, the plates' shape)
    # overrides whatever arrived, so the stored settings say what was drawn.
    settings = story_rules(edition).fit(settings)
    # Read the upload before billing anything: a missing, oversized or
    # unreadable file never reaches the model, so it must not spend quota.
    raw = await _read_upload(photo, container)
    owner = _user_id(session)
    if not reasons and not fresh:
        reused = await _portrait_already_drawn(
            container, raw, owner or "", edition, cast_key, settings
        )
        if reused is not None:
            payload = _cartoon_payload(
                reused, settings, container.settings.generation_timeout_seconds
            )
            payload.update(provider_call_count=0, billed_image_count=0, reused=True)
            return payload
    # The brake comes first: a request refused for being over this minute's
    # allowance never touches the wallet, so there is nothing to give back.
    # The fixed class account is exempt so repeated reviews are not blocked.
    limited = not is_grader_session(session)
    if limited:
        _check_generation_rate(request, container, tokens=settings.candidates)
    # A portrait is a purchase like any other picture: its price is taken before
    # the model is asked, so an account that cannot pay draws nothing. The
    # reference comes back so unused candidates can be returned to the wallet.
    try:
        portrait_charge = await asyncio.to_thread(
            _charge_portrait, container, owner, settings.candidates
        )
    except PaymentRequired:
        # Refused for money: the images were never drawn, so give the minute's
        # allowance back rather than charging the next attempt for both.
        if limited:
            container.rate_limiter.refund(_client_key(request), settings.candidates)
        raise
    pipeline = container.pipeline
    budget = container.settings.generation_timeout_seconds
    feedback = _rejection_from_form(reasons or [])

    def work() -> Draft:
        decoded = decode_upload(raw)
        return pipeline.cartoonify(
            photo_data=decoded.data,
            photo_media_type=decoded.media_type,
            settings=settings,
            story=edition,
            rejection=feedback,
            character=cast_key or None,
        )

    try:
        draft = await _run_gated(container, work, "cartoonify")
    except (InvalidImage, ServerBusy):
        # Neither path reached the provider (the image failed to decode, or the
        # gate refused the request before any call), so the admission and the
        # money are both returned in full.
        if limited:
            container.rate_limiter.refund(_client_key(request), settings.candidates)
        await asyncio.to_thread(
            _refund_portrait, container, owner, portrait_charge, settings.candidates
        )
        raise

    # A provider that cannot return alternatives answers with fewer images
    # than were provisioned; charge only the images actually produced.
    unused = settings.candidates - len(draft.candidates)
    if unused > 0:
        if limited:
            container.rate_limiter.refund(_client_key(request), unused)
        await asyncio.to_thread(_refund_portrait, container, owner, portrait_charge, unused)
    await asyncio.to_thread(
        container.portraits.record_draw, draft, user_id=_user_id(session), rejection=feedback
    )
    return _cartoon_payload(draft, settings, budget)


@router.post("/photo", status_code=status.HTTP_201_CREATED)
async def keep_photo(
    container: ContainerDep,
    settings: SettingsDep,
    photo: UploadFile = File(..., description="A photo of a person. JPEG, PNG or WEBP."),
    story: str = Form(..., description="The story the photo is for."),
    character: str = Form("", description="Optional photoable cast key; blank is the star."),
) -> dict[str, object]:
    """Keep the photo as the book's face reference, with no cartoon drawn.

    The studio's "Next" uses this for a face the visitor did not ask to see
    drawn: nothing is sent to the image provider and nothing is billed. The
    draft's portrait *is* the photo, so the book start and the page runner
    treat it exactly like an approved portrait that happens to be the photograph.
    """
    await _refuse_if_paused(container, "Keeping a photo")
    edition = await asyncio.to_thread(new_book_edition, container, story)
    cast_key = character.strip()
    if cast_key and not edition.can_photograph(cast_key):
        raise InvalidSettings(
            f"There is no character slot for {cast_key!r} — it cannot be given a photo."
        )
    settings = story_rules(edition).fit(settings)
    raw = await _read_upload(photo, container)
    decoded = await asyncio.to_thread(decode_upload, raw)
    draft = Draft(
        generation_id=uuid4().hex,
        settings=settings,
        cartoon_prompt="",
        candidates=(decoded.data,),
        candidate_media_types=(decoded.media_type,),
        photo_data=decoded.data,
        photo_media_type=decoded.media_type,
        provider="none",
        model="photo",
        cast_key=cast_key,
        story_key=edition.key,
    )
    await asyncio.to_thread(container.store.save_draft, draft)
    return {"generation_id": draft.generation_id, "photo_only": True}


@router.post("/cartoonify/{generation_id}/choose", status_code=status.HTTP_201_CREATED)
async def choose_candidate(
    generation_id: str,
    container: ContainerDep,
    session: CurrentSessionDep,
    index: int = Form(..., ge=0, description="Which alternative to keep; 0 is the default."),
) -> dict[str, object]:
    """Keep one of a draft's alternatives as the portrait the book will use.

    The chosen take is saved as a new draft holding that one portrait, so the
    start endpoint — which always uses a draft's first portrait — draws the
    book around the take the visitor picked. No image is made, so nothing is
    billed and no rate token is spent. The original draft is left alone and
    expires on its own schedule.
    """
    store = container.store
    draft = await asyncio.to_thread(store.load_draft, generation_id)
    if draft is None:
        raise UnknownGeneration(generation_id)
    try:
        chosen = draft.with_candidate(index)
    except IndexError as exc:
        raise InvalidSettings(
            f"That portrait has {len(draft.candidates)} alternative(s); "
            f"there is no number {index}."
        ) from exc
    chosen = replace(chosen, generation_id=uuid4().hex)
    await asyncio.to_thread(store.save_draft, chosen)
    await asyncio.to_thread(
        container.portraits.record_choice,
        chosen,
        source_id=generation_id,
        index=index,
        user_id=_user_id(session),
    )
    payload = _cartoon_payload(
        chosen, chosen.settings, container.settings.generation_timeout_seconds
    )
    # Choosing draws nothing: say so, rather than echoing the original call.
    payload.update(stage="chosen", provider_call_count=0, billed_image_count=0)
    return payload


# --- shared helpers ---------------------------------------------------------


async def _portrait_already_drawn(
    container: ContainerDep,
    raw: bytes,
    owner: str,
    edition: StoryEdition,
    cast_key: str,
    settings: CartoonSettings,
) -> Draft | None:
    """A draft made from a saved book's portrait of this very photo, or None."""
    books = container.book_store

    def work() -> Draft | None:
        decoded = decode_upload(raw)
        portrait = portrait_from_a_book(
            books,
            user_id=owner,
            story_key=edition.key,
            character=cast_key,
            photo=decoded.data,
            settings=settings,
        )
        if portrait is None:
            return None
        draft = Draft(
            generation_id=uuid4().hex,
            settings=settings,
            cartoon_prompt=(
                build_cast_portrait_prompt(edition, cast_key, settings)
                if cast_key
                else build_cartoon_prompt(settings, story=edition)
            ),
            candidates=(portrait,),
            candidate_media_types=(media_type_for(portrait),),
            photo_data=decoded.data,
            photo_media_type=decoded.media_type,
            provider="reused",
            model="reused",
            cast_key=cast_key,
            story_key=edition.key,
        )
        container.store.save_draft(draft)
        return draft

    return await _run_gated(container, work, "cartoonify")


def _charge_portrait(container: ContainerDep, user_id: str | None, count: int) -> str | None:
    """Take the price of a portrait's pictures, before any is drawn.

    Each candidate is one picture and is paid for like any other picture drawn
    on request. A deployment without payments, and a visitor with no account to
    charge, draw for free — that is the local/demo behaviour and the promise a
    password-only deployment makes.

    Returns:
        The charge's reference, so candidates the provider never returned can
        be paid back; None when nothing was charged.
    """
    if container.payments is None or not user_id:
        return None
    price = container.wallet.picture_price_cents
    balance = container.wallet.balance_cents(user_id)
    amount = price * count
    noun = "picture" if count == 1 else "pictures"
    if balance < amount:
        raise PaymentRequired(
            f"A portrait is {format_cents(price)} a picture, so {count} {noun} "
            f"cost{'s' if count == 1 else ''} {format_cents(amount)} — and your "
            f"wallet has {format_cents(balance)}. Add money with the + $5 button "
            "in the header, or on your wallet page, then upload the photo again."
        )
    reference = f"portrait:{uuid4().hex}"
    try:
        container.wallet.charge_picture(
            user_id,
            reference=reference,
            count=count,
            description=f"A portrait for a new book — {count} {noun}, {format_cents(amount)}",
        )
    except InsufficientFunds as exc:  # pragma: no cover - the balance was just read
        raise PaymentRequired(
            f"A portrait is {format_cents(price)} a picture and your wallet has "
            f"{format_cents(container.wallet.balance_cents(user_id))}."
        ) from exc
    return reference


def _refund_portrait(
    container: ContainerDep, user_id: str | None, reference: str | None, count: int
) -> None:
    """Give back pictures the provider was paid for and did not return."""
    if reference is None or not user_id or count < 1:
        return
    try:
        container.wallet.refund_picture(
            user_id,
            reference=f"{reference}:unused-{count}",
            count=count,
            description=(
                f"A portrait's {count} picture{'s' if count != 1 else ''} not drawn "
                "— returned to your balance"
            ),
        )
    except Exception:  # pragma: no cover - a returned fee must never fail a request
        logger.warning("cartoonify.refund_failed user=%s", user_id, exc_info=True)


def _rejection_from_form(reasons: list[str]) -> RejectionFeedback:
    """Validate the review stage's rejection chips into closed-set feedback.

    The guard that closed-set feedback buys us: an unknown or malformed reason
    is a validation error here, not a sentence smuggled into a prompt.
    """
    try:
        return RejectionFeedback(reasons=tuple(RejectionReason(reason) for reason in reasons))
    except ValueError as exc:
        raise InvalidSettings(
            f"Unknown rejection reason in {reasons!r}. "
            f"Valid values: {', '.join(r.value for r in RejectionReason)}."
        ) from exc


async def _refuse_if_paused(container: ContainerDep, doing: str) -> None:
    """Raise `WorkPaused` while the operator has stopped new paid work (Idea 10)."""
    if await asyncio.to_thread(container.switches.is_on, SWITCH_NEW_BOOKS):
        raise WorkPaused(
            f"{doing} is paused for a little while. Nothing has been charged — "
            "come back shortly, and anything already made is safe."
        )


def _check_generation_rate(request: Request, container: ContainerDep, tokens: int = 1) -> None:
    """Admit the request (or refuse it) and bill its images at once.

    `tokens` is the number of billable images this request will cost —
    candidate portraits included. Counting images rather than requests is
    what keeps the per-minute number honest.
    """
    if not container.rate_limiter.allow(_client_key(request), tokens):
        raise GenerationRateLimited(
            "This client has reached the image-generation limit for this minute. "
            "Please wait and try again."
        )


def _client_key(request: Request) -> str:
    """The rate-limit key for a request: its client address, or a stand-in."""
    return request.client.host if request.client else "unknown"


async def _read_upload(photo: UploadFile, container: ContainerDep) -> bytes:
    """Read and size-check the upload, before anything decodes it.

    ``UploadFile.read()`` with no size reads the whole multipart part into RAM.
    Read in bounded chunks and stop as soon as the configured limit is crossed.
    """
    limit = container.settings.max_upload_bytes
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        chunk = await photo.read(min(1024 * 1024, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise InvalidImage(
                f"That photo is larger than the {container.settings.max_upload_mb}MB limit."
            )

    raw = b"".join(chunks)
    if not raw:
        raise InvalidImage("No photo was uploaded.")
    return raw


async def _run_gated(
    container: ContainerDep,
    work: Callable[[], _T],
    label: str,
) -> _T:
    """Run blocking work on a worker thread under the gate and the time budget.

    One budget covers the wait for a slot and the work itself, not one each.
    The abort belongs to the provider's own HTTP timeout, so the task is
    shielded; the worker keeps the slot until it genuinely finishes.
    """
    budget = container.settings.generation_timeout_seconds
    deadline = asyncio.get_running_loop().time() + budget

    try:
        async with container.gate.lease(timeout=budget) as slot:
            task = asyncio.create_task(asyncio.to_thread(work))
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            try:
                return await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
            except TimeoutError as exc:
                slot.transfer()
                task.add_done_callback(lambda _finished: slot.release())
                logger.warning("api.%s_timeout budget=%.0fs", label, budget)
                raise GenerationTimeout(
                    f"Generation did not finish within {budget:.0f} seconds. "
                    "The image model was slower than expected — try again, or use "
                    "a simpler style."
                ) from exc
    except GateTimeout as exc:
        raise ServerBusy(str(exc)) from exc


def _cartoon_payload(
    draft: Draft,
    settings: CartoonSettings,
    budget: float,
) -> dict[str, object]:
    """Response for the portrait pass: the portrait, its alternatives, the ids
    the book-start call needs.

    The provider and the model are deliberately absent: which backend drew the
    picture is the operator's business, chosen in the environment, and a
    visitor has no use for it. Both stay on the stored draft, server-side.
    """
    urls = draft_urls(draft.generation_id)
    return {
        "generation_id": draft.generation_id,
        "stage": "cartoonified",
        "settings": settings.model_dump(mode="json"),
        "prompts": {"cartoon": draft.cartoon_prompt},
        "images": {
            "cartoon_url": urls["cartoon"],
            "candidate_urls": [
                candidate_url(draft.generation_id, index)
                for index in range(len(draft.candidates))
            ],
        },
        "candidate_count": len(draft.candidates),
        "cast_key": draft.cast_key,
        "provider_call_count": 1,
        "billed_image_count": len(draft.candidates),
        "timeout_budget_seconds": budget,
    }


def _options(enum_cls: type[StrEnum]) -> list[dict[str, str]]:
    """Enum values as `{value, label}` pairs, with the same labels the page uses."""
    return [{"value": value, "label": label} for value, label in choices_for(enum_cls)]
