# ruff: noqa: RUF001 -- the typography cases are curly quotes on purpose.
"""The finished book read on screen: a book, and a light one (UI.org bundle B).

* G4/U8: every story page is one surface (art, then its words on the page, a
  folio) and the cover carries its title, as the shelf and the PDF do;
* U7: a finished book opens on its cover;
* P1/P2: pictures reach the screen as sized WebP under versioned URLs that a
  browser may keep for a year, while a stale version is revalidated;
* typographic punctuation in the reader and the PDF alike.
"""

from __future__ import annotations

import io
import re
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from app.services.book_outline import book_leaves
from app.services.book_store import BookStatus
from app.services.pictures import (
    DISPLAY_WIDTHS,
    THUMB_WIDTH,
    VARIANT_WIDTHS,
    encode_variant,
    page_slot,
    picture_set,
    slot_page,
)
from app.services.typography import book_text
from tests.test_frontend_structure import STATIC, _book, _wait

#: How long a finished book may take to hand its job lease back: the release
#: runs in an executor after the task ends, so it is never in the same tick as
#: the status write that says the book is done.
LEASE_RELEASE_SECONDS = 5.0


@pytest.fixture
def finished(client: TestClient) -> tuple[TestClient, str]:
    book_id = _book(client)
    assert _wait(client, book_id)["status"] == "complete"
    return client, book_id


# --- the URL scheme ---------------------------------------------------------------


def test_the_poll_document_carries_no_story_text(
    finished: tuple[TestClient, str],
) -> None:
    """S4: the document is rewritten on every stage change and polled every 1.5 s.

    It carries what changes — the number, title, status, picture URLs and
    version — and not each page's prose; the words are rendered into the book
    page itself.
    """
    client, book_id = finished
    payload = client.get(f"/api/book/{book_id}").json()
    assert payload["pages"]
    assert all("story" not in page for page in payload["pages"])
    # The words are still on the page the reader opens.
    html = client.get(f"/books/{book_id}").text
    assert 'class="spread-story' in html
    assert "Milky-White" in html


def test_a_finished_book_has_given_its_job_lease_back(
    finished: tuple[TestClient, str],
) -> None:
    """B9: the lease is released when the job ends, whoever ended it.

    Otherwise a finished book would stay locked out for the length of the
    lease, and the next boot could not resume a paused one.
    """
    client, book_id = finished
    store = client.app.state.container.book_store  # type: ignore[attr-defined]
    # The status says "complete" before the task's done callback returns the
    # lease (it is released in an executor), so a test that counted pictures
    # and asked immediately was racing the runner by a few milliseconds under
    # a loaded suite. Waiting for the release is the property; asking for it to
    # be instantaneous is not.
    deadline = time.monotonic() + LEASE_RELEASE_SECONDS
    while not store.claim_job(book_id, "another-worker", ttl_seconds=60):
        assert time.monotonic() < deadline, "the finished book still holds its lease"
        time.sleep(0.01)
    store.release_job(book_id, "another-worker")


def test_a_finished_book_arrives_with_its_screen_copies_already_made(
    finished: tuple[TestClient, str],
) -> None:
    """S2/B12: the first view used to pay 42 encodes, one page at a time.

    A page is saved at the size the PDF embeds; the 240 px thumbnail and the
    800 px page are made on the render's image pool as each picture is saved,
    so a reader opening the finished book finds them already there. The
    1600 px copy stays lazy — only a large screen asks for it.
    """
    client, book_id = finished
    store = client.app.state.container.book_store  # type: ignore[attr-defined]
    pages = client.get(f"/api/book/{book_id}").json()["pages"]
    slots = {page_slot(int(page["number"])) for page in pages if page["status"] == "done"}
    assert slots
    for slot in sorted(slots):
        sha = store.picture_sha(book_id, slot)
        assert sha is not None, f"{slot} has no stored hash"
        assert store.read_variant(book_id, slot, THUMB_WIDTH, sha) is not None, slot
        assert store.read_variant(book_id, slot, DISPLAY_WIDTHS[0], sha) is not None, slot
        assert store.read_variant(book_id, slot, DISPLAY_WIDTHS[-1], sha) is None, slot


def test_a_picture_set_names_every_size_under_one_version() -> None:
    pictures = picture_set("/book-media/b/pages/3", "ab" * 32)
    assert pictures.src == "/book-media/b/pages/3?w=1600&v=abababababababab"
    assert pictures.srcset.count("&v=abababababababab") == 2
    assert "800w" in pictures.srcset and "1600w" in pictures.srcset
    assert pictures.thumb == f"/book-media/b/pages/3?w={THUMB_WIDTH}&v=abababababababab"


def test_a_picture_without_a_hash_falls_back_to_its_plain_url() -> None:
    pictures = picture_set("/book-media/b/cover", None)
    assert (pictures.src, pictures.srcset, pictures.thumb) == (
        "/book-media/b/cover",
        "",
        "/book-media/b/cover",
    )


def test_slots_round_trip() -> None:
    assert page_slot(0) == "cover"
    assert slot_page(page_slot(7)) == 7
    for slot in ("cover", "portrait", "page-0", "page-x", "pages-2"):
        assert slot_page(slot) is None


def test_a_variant_is_webp_and_never_enlarged() -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (1152, 864), (200, 120, 40)).save(buffer, format="PNG")
    small = encode_variant(buffer.getvalue(), 800)
    large = encode_variant(buffer.getvalue(), 1600)
    with Image.open(io.BytesIO(small)) as image:
        assert (image.format, image.size) == ("WEBP", (800, 600))
    with Image.open(io.BytesIO(large)) as image:
        assert image.size == (1152, 864)
    with pytest.raises(ValueError, match="px wide"):
        encode_variant(buffer.getvalue(), 333)


# --- serving ------------------------------------------------------------------------


def test_a_current_version_is_kept_for_a_year_and_is_small(
    finished: tuple[TestClient, str],
) -> None:
    client, book_id = finished
    page = next(
        entry
        for entry in client.get(f"/api/book/{book_id}").json()["pages"]
        if entry["number"] == 1
    )
    full = client.get(page["url"])
    sized = client.get(page["src"])
    assert sized.status_code == 200
    assert sized.headers["content-type"] == "image/webp"
    assert sized.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert len(sized.content) < len(full.content)
    # A second view is the stored copy, byte for byte.
    assert client.get(page["src"]).content == sized.content
    # And a revalidation is a 304.
    again = client.get(page["src"], headers={"If-None-Match": sized.headers["etag"]})
    assert again.status_code == 304


def test_a_stale_version_gets_todays_picture_and_must_revalidate(
    finished: tuple[TestClient, str],
) -> None:
    client, book_id = finished
    response = client.get(f"/book-media/{book_id}/cover?w=800&v=0000000000000000")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, max-age=0, must-revalidate"


def test_only_the_named_widths_exist(finished: tuple[TestClient, str]) -> None:
    client, book_id = finished
    assert client.get(f"/book-media/{book_id}/pages/1?w=1000").status_code == 422
    for width in VARIANT_WIDTHS:
        assert client.get(f"/book-media/{book_id}/portrait?w={width}").status_code == 200


def test_a_variant_is_dropped_with_its_book(finished: tuple[TestClient, str]) -> None:
    client, book_id = finished
    assert client.get(f"/book-media/{book_id}/pages/1?w=800").status_code == 200
    assert client.delete(f"/api/book/{book_id}").status_code in (200, 204)
    assert client.get(f"/book-media/{book_id}/pages/1?w=800").status_code == 404


# --- the page -------------------------------------------------------------------------


def test_the_reader_sets_every_page_as_a_book(finished: tuple[TestClient, str]) -> None:
    client, book_id = finished
    html = client.get(f"/books/{book_id}").text
    # The cover carries its title, as the shelf and the PDF do (U8).
    cover = re.search(r'id="spread-0".*?</article>', html, flags=re.DOTALL)
    assert cover is not None
    assert 'class="book-cover-title"' in cover.group(0)
    # Story pages: sized art, the words on the page, a folio; page 1 a drop cap.
    assert html.count('class="leaf-text"') == 20
    assert html.count('class="folio"') == 20
    # Story page n is page n (P4): its folio, its map tile and the PDF agree.
    folios = re.findall(r'class="folio"[^>]*>(\d+)<', html)
    assert folios == [str(number) for number in range(1, 21)]
    assert 'aria-label="Page 1,' in html
    assert 'class="map-number">1<' in html
    assert 'class="spread-story story-text drop-cap"' in html
    assert 'class="reader-tools" id="reader-tools"' in html
    assert "srcset=" in html and "?w=800&amp;v=" in html
    # The page picker stays, folded, once the book is finished (U9).
    assert re.search(r'<details class="page-picker" id="page-picker">', html)
    assert f"/book-media/{book_id}/pages/1?w={THUMB_WIDTH}&amp;v=" in html
    # Nothing straight where a printer would curl it.
    for story in re.findall(r'<p class="spread-story[^"]*">(.*?)</p>', html):
        assert "'" not in story and "&#39;" not in story


def test_a_finished_book_says_when_it_goes_and_what_to_do_next(
    finished: tuple[TestClient, str],
) -> None:
    """I6/I4: the footer promises seven days; the page says which day, and the
    finished book offers somewhere to go next as well as something to read."""
    client, book_id = finished
    html = client.get(f"/books/{book_id}").text
    assert 'id="book-expiry"' in html
    assert "stays here until" in html
    assert 'id="make-another"' in html


def test_the_expiry_is_the_day_this_book_goes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Six days old means tomorrow, and that is soon; a fresh book is not."""
    from datetime import UTC, datetime, timedelta

    from app.routes.web import _expiry

    now = datetime.now(UTC)
    stale, soon = _expiry((now - timedelta(days=6)).isoformat(), 7)
    assert soon
    assert stale
    fresh, quiet = _expiry(now.isoformat(), 7)
    assert fresh and not quiet
    assert _expiry("not a timestamp", 7) == ("", False)


def test_the_reader_tools_wait_for_the_first_story_page(
    finished: tuple[TestClient, str],
) -> None:
    """The cover is not something to read aloud or turn (U2)."""
    client, book_id = finished
    client.app.state.container.book_store.save_status(
        book_id,
        BookStatus.RENDERING,
        [{"number": 0, "status": "done"}],
    )
    html = client.get(f"/books/{book_id}").text
    assert 'class="reader-tools hidden" id="reader-tools"' in html


def test_the_waiting_stage_shows_the_child_and_names_each_page(
    finished: tuple[TestClient, str],
) -> None:
    """Idea 9: the cover's wait is the portrait, and a waiting tile says its scene.

    A finished book has the pictures themselves, so neither appears there.
    """
    client, book_id = finished
    done = client.get(f"/books/{book_id}").text
    assert 'class="map-title"' not in done
    assert 'class="waiting-portrait"' not in done

    # A book being drawn: every picture still pending, the portrait already on
    # the book (it is saved when the book starts).
    client.app.state.container.book_store.save_status(
        book_id,
        BookStatus.RENDERING,
        [{"number": number, "status": "pending"} for number in range(0, 21)],
    )
    waiting = client.get(f"/books/{book_id}").text

    assert 'class="waiting-portrait"' in waiting
    assert f"/book-media/{book_id}/portrait" in waiting
    assert len(re.findall(r'class="map-title"', waiting)) == 21


def test_the_show_stops_the_moment_the_reader_turns_a_page() -> None:
    """Idea 9: the stage follows the pictures only until the reader takes over."""
    source = (STATIC / "book-live.js").read_text()
    assert 'if (userNavigated || document.hidden || state !== "rendering") return;' in source


def test_the_wait_before_page_one_has_its_own_caption() -> None:
    """S4: between the button and page 1 the reader is told work is happening."""
    source = (STATIC / "book-live.js").read_text()
    assert 'payload.phase === "preparing"' in source
    assert "Getting the pictures ready" in source


def test_a_book_that_has_not_started_says_it_is_getting_ready(
    finished: tuple[TestClient, str],
) -> None:
    """todo 11-17 #2: the first paint said "0 of 21 pictures ready" and nothing
    else, for the whole wait before the first picture.

    A new book is stored as plain "pending" until its job reaches the drawing,
    so the page names that wait in words, in the same words the poll uses.
    """
    client, book_id = finished
    store = client.app.state.container.book_store  # type: ignore[attr-defined]
    store.save_status(book_id, BookStatus.PENDING, [], title="Mia and the Beanstalk")
    html = client.get(f"/books/{book_id}").text
    assert "Getting the pictures ready — the drawing starts in a moment." in html
    assert "Drawing your book" not in html
    assert "0 of 21 pictures ready" not in html


@pytest.mark.parametrize(
    ("phase", "words"),
    [
        ("preparing", "Getting the pictures ready"),
        ("assembling", "Every picture is drawn — putting the book together."),
        ("pages", "Drawing the pictures — 0 of 21 pictures ready."),
    ],
)
def test_the_first_caption_names_the_stage_the_book_is_in(
    finished: tuple[TestClient, str], phase: str, words: str
) -> None:
    """todo 11-17 #2: the caption says what is happening, not only a count."""
    client, book_id = finished
    store = client.app.state.container.book_store  # type: ignore[attr-defined]
    store.save_status(
        book_id,
        BookStatus.RENDERING,
        [{"number": number, "status": "pending"} for number in range(0, 21)],
        title="Mia and the Beanstalk",
        extra={"phase": phase},
    )
    html = client.get(f"/books/{book_id}").text
    assert words in html


def test_a_paused_book_is_not_told_that_it_is_starting(
    finished: tuple[TestClient, str],
) -> None:
    """The operator's pause leaves the status at pending; it is not a start."""
    client, book_id = finished
    store = client.app.state.container.book_store  # type: ignore[attr-defined]
    store.save_status(
        book_id,
        BookStatus.PENDING,
        [{"number": number, "status": "pending"} for number in range(0, 21)],
        title="Mia and the Beanstalk",
        extra={"phase": "paused"},
    )
    html = client.get(f"/books/{book_id}").text
    assert "Drawing is paused for a moment." in html
    assert "Getting the pictures ready" not in html


def test_the_poll_document_hands_over_each_picture_as_it_finishes(
    finished: tuple[TestClient, str],
) -> None:
    """todo 11-17 #2: a thumbnail appears in the page map as each picture lands.

    The poll document carries the sized, versioned thumbnail (and the page's
    srcset) the moment a page is done, so the reader drops it into the map
    rather than waiting for the finished book to be reloaded.
    """
    client, book_id = finished
    pages = client.get(f"/api/book/{book_id}").json()["pages"]
    done = [page for page in pages if page["status"] == "done"]
    assert done
    for page in done:
        assert f"?w={THUMB_WIDTH}" in page["thumb"]
        assert "?w=800" in page["srcset"] and "?w=1600" in page["srcset"]


def test_every_leaf_is_one_page_of_the_books_own_shape(
    finished: tuple[TestClient, str],
) -> None:
    """todo 11-17 #1: the copyright page was a size of its own and the whole
    preview turned landscape with it; the PDF never did.

    Every leaf is one page box of the book's format: the cover, the copyright
    page, the story, The End and About. Nothing gives the copyright page a
    width or a height of its own, and the page's shape is stated per format in
    the stylesheet, so a page is the right shape before the script measures the
    window and nothing is laid out square and then jumps.
    """
    client, book_id = finished
    html = client.get(f"/books/{book_id}").text
    # The copyright page is an ordinary leaf: no inline size, no style at all.
    leaf = re.search(r'<article class="spread leaf copyright-spread"[^>]*>', html)
    assert leaf is not None
    assert "style=" not in leaf.group(0)
    assert 'data-kind="copyright"' in leaf.group(0)
    css = (STATIC / "style.css").read_text()
    box = css.split("\n.leaf {", 1)[1].split("}", 1)[0]
    assert "width: var(--page-w);" in box and "height: var(--page-h);" in box
    # The copyright leaf and the matter boxes set no size of their own.
    matter_leaf = css.split(".copyright-spread,", 1)[1].split("}", 1)[0]
    assert "width" not in matter_leaf and "height" not in matter_leaf
    matter_page = css.split(".matter-page {", 1)[1].split("}", 1)[0]
    assert re.search(r"(^|\s)height:", matter_page) is None
    assert "min-height: 0" in matter_page
    # Each format's own page shape, as the PDF sets it, before the script runs.
    assert "--page-h: calc(var(--page-w) * var(--page-shape));" in css
    assert '.reader[data-format="letter"] {\n  --page-shape: 1.2941;' in css
    assert '.reader[data-format="wide"] {\n  --page-shape: 0.7727;' in css


def test_only_a_wide_book_ever_opens_flat() -> None:
    """todo 11-17 #1: a square or tall book is never landscape on screen.

    The page shape comes from the book's format alone — never from the window's
    width and never from a page's contents — and a book opens flat (two pages
    across) only when it was made wide.
    """
    layout = (STATIC / "reader-layout.js").read_text()
    assert "const PAGE_SHAPE = { square: 1, letter: 11 / 8.5, wide: 8.5 / 11 };" in layout
    assert 'if (format !== "wide") {' in layout
    wide_branch = layout.split('if (format !== "wide") {', 1)[1]
    assert 'layout = "spread";' in wide_branch
    # "spread" is never chosen anywhere else.
    assert layout.count('layout = "spread"') == 1


def test_a_finished_book_opens_on_its_cover() -> None:
    source = (STATIC / "book-live.js").read_text()
    assert 'if (status === "complete") return 0;' in source
    assert 'if (status === "complete") return lastIndex;' not in source


def test_the_reader_bar_numbers_story_page_n_as_n() -> None:
    """P4: "Page n of 20", the number on the folio and in the PDF."""
    source = (STATIC / "book-live.js").read_text()
    assert "label: `Page ${number} of ${storyPages}`" in source
    assert "${position + 1}" not in source


def test_the_reader_has_every_page_the_pdf_has(finished: tuple[TestClient, str]) -> None:
    """R1/R4: the reader's leaves are the PDF's pages, in the PDF's order."""
    client, book_id = finished
    html = client.get(f"/books/{book_id}").text
    kinds = re.findall(r'<article class="spread[^"]*"[^>]*data-kind="([a-z]+)"', html)
    assert kinds == [str(leaf) for leaf in book_leaves(20)]
    pdf = client.get(f"/book-media/{book_id}/pdf")
    assert pdf.status_code == 200
    assert len(PdfReader(io.BytesIO(pdf.content)).pages) == len(kinds)
    # The copyright page says what the PDF's says.
    copyright_leaf = re.search(r'data-kind="copyright".*?</article>', html, flags=re.DOTALL)
    assert copyright_leaf is not None
    assert "All rights reserved." in copyright_leaf.group(0)
    assert "Made for" in copyright_leaf.group(0)
    # "The End" is a page of its own, not a line on the About page.
    about = re.search(r'data-kind="about".*?</article>', html, flags=re.DOTALL)
    assert about is not None and "The End" not in about.group(0)


def test_the_face_edit_says_whose_he_or_she_the_portrait_follows() -> None:
    source = (STATIC / "book-live.js").read_text()
    assert 'portraitForm.append("photo_gender", bookGender)' in source


# --- typography ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "printed"),
    [
        ("'Go straight there,' she said.", "‘Go straight there,’ she said."),
        ('"Fee-fi-fo-fum!"', "“Fee-fi-fo-fum!”"),
        ("Jack's beans", "Jack’s beans"),
        ("up -- and up...", "up—and up…"),
        ('צה"ל', 'צה"ל'),
    ],
)
def test_book_text_sets_punctuation_like_a_printer(typed: str, printed: str) -> None:
    assert book_text(typed) == printed
