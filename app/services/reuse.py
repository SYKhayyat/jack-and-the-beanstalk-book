"""Pictures already drawn: nothing is paid for twice.

Nothing is cached on the side. The books are the cache: a new portrait or a new
book looks among saved books, anyone's, for pictures made from the same inputs
and copies them. Only pictures are copied, never a name or any words. Deleting a
book (or the account) or letting it expire takes its pictures out of reach.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property

from app.models.book import BookPage
from app.models.settings import CartoonSettings
from app.models.story import StoryEdition
from app.services.book_store import BookRecord, BookStore, StoredPicture
from app.services.template_store import PinnedPlate, PinnedPremade, TemplateStore

__all__ = ["pictures_from_books", "portrait_from_a_book"]


def _look(settings: CartoonSettings) -> dict[str, object]:
    """The settings a portrait depends on: the page shape is chosen later."""
    return settings.model_dump(mode="json", exclude={"aspect_ratio", "candidates"})


def _art(settings: CartoonSettings, *, star: bool) -> dict[str, object]:
    """The settings a page's picture depends on.

    Without the child on it, only the drawing style and the page shape matter.
    """
    if star:
        return settings.model_dump(mode="json", exclude={"candidates"})
    return settings.model_dump(
        mode="json", include={"cartoon_style", "cartoon_intensity", "aspect_ratio"}
    )


def portrait_from_a_book(
    books: BookStore,
    *,
    user_id: str,
    story_key: str,
    character: str,
    photo: bytes,
    settings: CartoonSettings,
) -> bytes | None:
    """The portrait a saved book already has for this photo."""
    for book_id in books.books_with_photo(
        story_key, photo, character=character, user_id=user_id
    ):
        if character:
            ref = books.load_characters(book_id).get(character)
            if ref is None or ref.portrait == ref.photo or ref.settings is None:
                continue
            if _look(ref.settings) == _look(settings):
                return ref.portrait
            continue
        record = books.load_record(book_id)
        if record is None or _look(record.settings) != _look(settings):
            continue
        portrait = books.read_portrait(book_id)
        # A face kept without a cartoon is the photograph itself: not a drawing.
        if portrait is not None and portrait != photo:
            return portrait
    return None


@dataclass
class _Inputs:
    """What one book's pictures are drawn from, read only as far as needed."""

    books: BookStore
    templates: TemplateStore
    record: BookRecord
    portrait_sha: str | None

    @cached_property
    def edition(self) -> StoryEdition:
        return self.templates.book_edition(self.record.book_id)

    @cached_property
    def plates(self) -> dict[int, PinnedPlate]:
        return self.templates.book_plates(self.record.book_id)

    @cached_property
    def premades(self) -> dict[int, PinnedPremade]:
        return self.templates.book_premades(self.record.book_id)

    @cached_property
    def faces(self) -> dict[str, tuple[bool, bytes]]:
        """Each cast member's face: whether the visitor gave it, and the picture."""
        fixed = self.templates.book_portraits(self.record.book_id)
        faces = {key: (False, face.image) for key, face in fixed.items()}
        visitor = self.books.load_characters(self.record.book_id)
        faces.update({key: (True, ref.portrait) for key, ref in visitor.items()})
        return faces


def _same_picture(mine: _Inputs, theirs: _Inputs, page: BookPage) -> bool:
    """Whether two books would draw this page from the same things."""
    number = page.number
    plate, premade = mine.plates.get(number), mine.premades.get(number)
    if theirs.plates.get(number) != plate or theirs.premades.get(number) != premade:
        return False
    shown = set(page.cast) | {slot.cast_key for slot in (plate.slots if plate else ())}
    star = (
        page.star_in_picture
        or mine.edition.star in shown
        or (premade is not None and premade.figure is not None)
    )
    if _art(mine.record.settings, star=star) != _art(theirs.record.settings, star=star):
        return False
    if star and mine.portrait_sha != theirs.portrait_sha:
        return False
    return all(
        mine.faces.get(key) == theirs.faces.get(key) for key in shown - {mine.edition.star}
    )


def pictures_from_books(
    books: BookStore,
    templates: TemplateStore,
    record: BookRecord,
    wanted: Iterable[int],
) -> dict[int, StoredPicture]:
    """Which of the `wanted` pictures (0 is the cover) another book already has.

    Each page is matched on its own: the story and its art, the look, and the
    faces of whoever is on that page. The name is not drawn, so it does not
    count, and nor do the words only the PDF prints (the About page).
    """
    missing = set(wanted) - books.saved_page_numbers(record.book_id)
    portrait = books.read_portrait(record.book_id)
    if not missing or portrait is None:
        return {}
    mine = _Inputs(books, templates, record, hashlib.sha256(portrait).hexdigest())
    pages = {page.number: page for page in (mine.edition.cover, *mine.edition.pages)}

    found: dict[int, StoredPicture] = {}
    for book_id, portrait_sha in books.books_to_copy_from(
        record.story_key, user_id=record.user_id or "", portrait=portrait
    ):
        if not missing:
            break
        if book_id == record.book_id:
            continue
        have = missing & books.saved_page_numbers(book_id)
        other = books.load_record(book_id) if have else None
        if other is None:
            continue
        theirs = _Inputs(books, templates, other, portrait_sha)
        if theirs.edition != mine.edition:
            continue
        for number in have:
            if number in pages and _same_picture(mine, theirs, pages[number]):
                picture = books.finished_picture(book_id, number)
                if picture is not None:
                    found[number] = picture
        missing -= found.keys()
    return found
