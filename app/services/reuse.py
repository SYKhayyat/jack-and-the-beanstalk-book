"""Pictures already drawn: the same photo does not pay the model twice.

Nothing is cached on the side. The books are the cache: a new portrait or a new
book looks among the same account's saved books for one made from the same
inputs and copies its pictures. Deleting a book (or the account) or letting it
expire therefore takes its pictures out of reach too, which is what the privacy
page promises. Reuse never crosses accounts.
"""

from __future__ import annotations

from collections.abc import Iterable

from app.models.settings import CartoonSettings
from app.services.book_store import BookRecord, BookStore, StoredPicture
from app.services.template_store import TemplateStore

__all__ = ["pictures_from_twins", "portrait_from_a_book"]


def _look(settings: CartoonSettings) -> dict[str, object]:
    """The settings a portrait depends on: the page shape is chosen later."""
    return settings.model_dump(mode="json", exclude={"aspect_ratio", "candidates"})


def portrait_from_a_book(
    books: BookStore,
    *,
    user_id: str,
    story_key: str,
    character: str,
    photo: bytes,
    settings: CartoonSettings,
) -> bytes | None:
    """The portrait one of this account's books already has for this photo."""
    for book_id in books.books_of_story(user_id, story_key):
        if character:
            ref = books.load_characters(book_id).get(character)
            if ref is None or ref.photo != photo or ref.portrait == ref.photo:
                continue
            if ref.settings is not None and _look(ref.settings) == _look(settings):
                return ref.portrait
            continue
        record = books.load_record(book_id)
        if record is None or _look(record.settings) != _look(settings):
            continue
        if books.read_source_photo(book_id) != photo:
            continue
        portrait = books.read_portrait(book_id)
        # A face kept without a cartoon is the photograph itself: not a drawing.
        if portrait is not None and portrait != photo:
            return portrait
    return None


def _cast_portraits(books: BookStore, book_id: str) -> dict[str, bytes]:
    return {key: ref.portrait for key, ref in books.load_characters(book_id).items()}


def pictures_from_twins(
    books: BookStore,
    templates: TemplateStore,
    record: BookRecord,
    wanted: Iterable[int],
) -> dict[int, StoredPicture]:
    """Which of the `wanted` pictures (0 is the cover) a twin of this book has.

    A twin has the same owner, the same pinned story and art, the same look,
    the same portraits and the same name in the story: everything a drawing
    depends on. Words only the PDF prints (the About page) do not count.
    """
    missing = set(wanted) - books.saved_page_numbers(record.book_id)
    if not missing or not record.user_id:
        return {}
    portrait = books.read_portrait(record.book_id)
    cast = _cast_portraits(books, record.book_id)
    edition = templates.book_edition(record.book_id)
    plates = templates.book_plates(record.book_id)
    premades = templates.book_premades(record.book_id)

    found: dict[int, StoredPicture] = {}
    for twin in books.books_of_story(record.user_id, record.story_key):
        if not missing:
            break
        if twin == record.book_id:
            continue
        other = books.load_record(twin)
        if (
            other is None
            or other.settings != record.settings
            or other.about.prompt_name != record.about.prompt_name
            or books.read_portrait(twin) != portrait
            or _cast_portraits(books, twin) != cast
            or templates.book_plates(twin) != plates
            or templates.book_premades(twin) != premades
            or templates.book_edition(twin) != edition
        ):
            continue
        for number in missing & books.saved_page_numbers(twin):
            picture = books.finished_picture(twin, number)
            if picture is not None:
                found[number] = picture
        missing -= found.keys()
    return found
