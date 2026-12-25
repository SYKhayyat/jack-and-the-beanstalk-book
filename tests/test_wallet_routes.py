"""The wallet as a visitor meets it: a page, Stripe, and a book that costs 99¢.

Stripe is replaced by a fake provider at the app boundary, so these tests run
the real routes, the real wallet and the real book runner — only the network
call is gone. A session is minted with the app's own codec, which is exactly
what the Google callback does after it has verified somebody.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.services.image_providers.base import GeneratedImage, ImageProvider, ImageRequest
from app.services.payments import (
    CheckoutSession,
    PaidCheckout,
    PaymentError,
    PaymentProvider,
    Refund,
)
from app.services.user_store import User
from app.services.wallet import FUNDING_AMOUNTS_CENTS
from app.sessions import SESSION_COOKIE, SessionKind
from tests.helpers import RecordingProvider, make_photo_bytes

SUB = "google-sub-1"


class FakeStripe(PaymentProvider):
    """A Stripe that remembers what it was asked to do."""

    name = "fake-stripe"

    def __init__(self, *, test_mode: bool = False) -> None:
        self.checkouts: list[dict[str, object]] = []
        self.reads: list[str] = []
        self.sessions: dict[str, PaidCheckout] = {}
        self.refunds: list[tuple[str, int]] = []
        self.fail_refund = False
        self.test_mode = test_mode

    def create_checkout(
        self,
        *,
        amount_cents: int,
        currency: str,
        success_url: str,
        cancel_url: str,
        reference: str,
    ) -> CheckoutSession:
        checkout_id = f"cs_{len(self.checkouts) + 1}"
        self.checkouts.append(
            {
                "id": checkout_id,
                "amount_cents": amount_cents,
                "currency": currency,
                "success_url": success_url,
                "cancel_url": cancel_url,
                "reference": reference,
            }
        )
        return CheckoutSession(
            id=checkout_id,
            url=f"https://checkout.stripe.test/{checkout_id}",
            amount_cents=amount_cents,
            currency=currency,
        )

    def read_checkout(self, session_id: str) -> PaidCheckout:
        self.reads.append(session_id)
        if session_id not in self.sessions:
            raise PaymentError("Stripe payment failed: no such session")
        return self.sessions[session_id]

    def refund(self, *, payment_intent: str, amount_cents: int) -> Refund:
        self.refunds.append((payment_intent, amount_cents))
        if self.fail_refund:
            raise PaymentError("Stripe payment failed: card_declined")
        return Refund(
            id=f"re_{len(self.refunds)}", amount_cents=amount_cents, status="succeeded"
        )


@contextmanager
def wallet_app(
    settings: Settings,
    provider: ImageProvider,
    payments: PaymentProvider,
    *,
    operator_sub: str = "",
) -> Iterator[tuple[TestClient, FakeStripe]]:
    """An app with Google mode on (so sessions carry an identity) and fake Stripe."""
    configured = settings.model_copy(
        update={
            "google_client_id": "client-id",
            "google_client_secret": "client-secret",
            "session_secret": "test-session-secret",
            "operator_sub": operator_sub,
        }
    )
    assert isinstance(payments, FakeStripe)
    app = create_app(configured, provider=provider, payments=payments)
    with TestClient(app) as client:
        # The Google callback records the person before it signs them in; the
        # stand-in session has to leave the same row behind, because a book is
        # filed under a real `users` row.
        client.app.state.container.user_store.upsert(User(sub=SUB, name="Shai"))
        token = client.app.state.sessions.issue(
            SessionKind.GOOGLE, ttl_seconds=3600, sub=SUB, name="Shai"
        )
        client.cookies.set(SESSION_COOKIE, token)
        yield client, payments


@pytest.fixture
def stripe() -> FakeStripe:
    return FakeStripe()


@pytest.fixture
def browser(settings: Settings, provider: RecordingProvider, stripe: FakeStripe):
    with wallet_app(settings, provider, stripe) as (client, fake):
        yield client, fake


def paid_session(
    stripe: FakeStripe, cents: int = 1000, *, paid: bool = True, reference: str = SUB
) -> str:
    session_id = f"cs_{len(stripe.sessions) + 10}"
    stripe.sessions[session_id] = PaidCheckout(
        id=session_id,
        amount_cents=cents,
        currency="usd",
        payment_intent=f"pi_{session_id}",
        paid=paid,
        reference=reference,
    )
    return session_id


def test_the_wallet_page_starts_empty(browser) -> None:
    client, _ = browser
    response = client.get("/wallet")
    assert response.status_code == 200
    assert "$0.00" in response.text
    assert "$0.99" in response.text
    for cents in FUNDING_AMOUNTS_CENTS:
        assert f'value="{cents}"' in response.text


def test_the_header_shows_the_balance_and_a_quick_add(browser) -> None:
    client, _ = browser
    # Away from the wallet, the header is the quick way to add $5.
    shelf = client.get("/").text
    assert 'aria-label="Add $5 to your wallet"' in shelf
    # The wallet page itself already has the Add money card, so the header
    # control stands down there (U6).
    page = client.get("/wallet").text
    assert 'aria-label="Wallet, balance $0.00"' in page
    assert 'aria-label="Add $5 to your wallet"' not in page
    # The card's own buttons are the one place the amount is chosen.
    assert "Add money" in page
    assert 'name="amount_cents" value="500"' in page


def test_the_shelf_shows_the_price_up_front(browser) -> None:
    client, _ = browser
    page = client.get("/").text
    assert "$0.99 · 20 pages and a cover" in page


def test_a_top_up_from_about_comes_back_to_about(browser) -> None:
    client, stripe = browser
    response = client.post(
        "/wallet/topup",
        data={"amount_cents": 500, "next": "/stories/jack_and_the_beanstalk/about"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    checkout = stripe.checkouts[-1]
    assert "next=%2Fstories%2Fjack_and_the_beanstalk%2Fabout" in str(checkout["success_url"])
    assert str(checkout["cancel_url"]).endswith(
        "/stories/jack_and_the_beanstalk/about?message=cancelled"
    )

    session_id = paid_session(stripe, 500)
    returned = client.get(
        "/wallet/return",
        params={"session_id": session_id, "next": "/stories/jack_and_the_beanstalk/about"},
        follow_redirects=False,
    )
    assert returned.status_code == 303
    assert (
        returned.headers["location"] == "/stories/jack_and_the_beanstalk/about?message=funded"
    )
    page = client.get(returned.headers["location"]).text
    assert "Your top-up arrived" in page
    assert "$5.00" in page


def test_about_shows_the_price_and_add_money_when_the_balance_is_short(browser) -> None:
    client, _ = browser
    page = client.get("/stories/jack_and_the_beanstalk/about").text
    assert "$0.99" in page
    assert "Your wallet has $0.00" in page
    assert "Add $5 to your wallet" in page
    assert 'form="about-topup"' in page
    assert 'action="/wallet/topup"' in page


def test_about_drops_add_money_once_the_balance_covers_a_book(browser) -> None:
    client, stripe = browser
    client.get(f"/wallet/return?session_id={paid_session(stripe, 500)}")
    page = client.get("/stories/jack_and_the_beanstalk/about").text
    assert "$0.99" in page
    assert 'form="about-topup"' not in page


def test_about_does_not_state_the_time_when_payments_are_off(
    settings: Settings, provider
) -> None:
    configured = settings.model_copy(
        update={
            "google_client_id": "client-id",
            "google_client_secret": "client-secret",
            "session_secret": "test-session-secret",
        }
    )
    app = create_app(configured, provider=provider)
    with TestClient(app) as client:
        client.app.state.container.user_store.upsert(User(sub=SUB, name="Shai"))
        token = client.app.state.sessions.issue(
            SessionKind.GOOGLE, ttl_seconds=3600, sub=SUB, name="Shai"
        )
        client.cookies.set(SESSION_COOKIE, token)
        page = client.get("/stories/jack_and_the_beanstalk/about").text
        assert "Watch the pictures arrive one by one." in page
        assert "five minutes" not in page
        assert "Add $5 to your wallet" not in page


def test_an_external_return_path_is_discarded(browser) -> None:
    client, stripe = browser
    client.post(
        "/wallet/topup",
        data={"amount_cents": 500, "next": "https://evil.example/x"},
        follow_redirects=False,
    )
    checkout = stripe.checkouts[-1]
    assert "next=%2Fwallet" in str(checkout["success_url"])
    assert str(checkout["cancel_url"]).endswith("/wallet?message=cancelled")

    returned = client.get(
        "/wallet/return",
        params={"session_id": paid_session(stripe, 500), "next": "https://evil.example/x"},
        follow_redirects=False,
    )
    assert returned.headers["location"] == "/wallet?message=funded"


@pytest.mark.parametrize(
    "next_path",
    ["/%2F%2Fevil.example/x", "/%5Cevil.example", "/\\evil.example"],
)
def test_a_smuggled_external_return_path_is_discarded(browser, next_path: str) -> None:
    """A browser may decode an escape into a separator; the app must not."""
    client, stripe = browser
    client.post(
        "/wallet/topup",
        data={"amount_cents": 500, "next": next_path},
        follow_redirects=False,
    )
    checkout = stripe.checkouts[-1]
    assert "next=%2Fwallet" in str(checkout["success_url"])

    returned = client.get(
        "/wallet/return",
        params={"session_id": paid_session(stripe, 500), "next": next_path},
        follow_redirects=False,
    )
    assert returned.headers["location"] == "/wallet?message=funded"


def test_the_ledger_filters_by_type_and_book(browser) -> None:
    client, _ = browser
    wallet = client.app.state.container.wallet  # type: ignore[attr-defined]
    wallet.fund(
        SUB,
        amount_cents=1000,
        session_id="cs_seed",
        payment_id="pi_seed",
        description="Top-up — $10.00",
    )
    wallet.charge_document(SUB, book_id="book-a", title="Maya and the Beanstalk")
    wallet.charge_document(SUB, book_id="book-b", title="Maya and the Wolf")

    page = client.get("/wallet?kind=charge").text
    assert "Maya and the Beanstalk" in page
    assert "Maya and the Wolf" in page
    assert "Top-up — $10.00" not in page

    page = client.get("/wallet?kind=funding").text
    assert "Top-up — $10.00" in page
    assert "Maya and the Beanstalk" not in page

    page = client.get("/wallet?book=book-a").text
    assert "Maya and the Beanstalk" in page
    # The other book stays in the dropdown so it can be selected, but only one
    # charge row is shown.
    assert page.count("Book fee") == 1
    assert "Top-up — $10.00" not in page


def test_the_balance_stays_visible_when_payments_are_off(settings: Settings, provider) -> None:
    configured = settings.model_copy(
        update={
            "google_client_id": "client-id",
            "google_client_secret": "client-secret",
            "session_secret": "test-session-secret",
        }
    )
    app = create_app(configured, provider=provider)
    with TestClient(app) as client:
        client.app.state.container.user_store.upsert(User(sub=SUB, name="Shai"))
        token = client.app.state.sessions.issue(
            SessionKind.GOOGLE, ttl_seconds=3600, sub=SUB, name="Shai"
        )
        client.cookies.set(SESSION_COOKIE, token)
        page = client.get("/").text
        assert 'aria-label="Wallet, balance $0.00"' in page
        assert "Add $5 to your wallet" not in page


def test_a_top_up_sends_the_visitor_to_stripe(browser) -> None:
    client, stripe = browser
    response = client.post(
        "/wallet/topup", data={"amount_cents": 1000}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "https://checkout.stripe.test/cs_1"
    assert stripe.checkouts[0]["amount_cents"] == 1000
    assert stripe.checkouts[0]["reference"] == SUB
    # Stripe replaces this placeholder on the paid return trip.
    assert "{CHECKOUT_SESSION_ID}" in str(stripe.checkouts[0]["success_url"])


def test_an_amount_outside_the_closed_set_never_reaches_stripe(browser) -> None:
    client, stripe = browser
    response = client.post("/wallet/topup", data={"amount_cents": 1})
    assert response.status_code == 400
    assert stripe.checkouts == []


def test_a_paid_session_credits_the_wallet_once(browser) -> None:
    client, stripe = browser
    session_id = paid_session(stripe, 1000)

    first = client.get(f"/wallet/return?session_id={session_id}", follow_redirects=False)
    assert first.status_code == 303
    assert first.headers["location"].endswith("message=funded")
    assert client.get("/wallet").text.count("$10.00") >= 1

    # A refreshed success page is the normal case, not an error.
    client.get(f"/wallet/return?session_id={session_id}")
    page = client.get("/wallet").text
    assert page.count("$10.00") >= 1
    assert "Top-up — $10.00" in page


def test_an_unpaid_session_is_not_credited(browser) -> None:
    client, stripe = browser
    session_id = paid_session(stripe, 1000, paid=False)
    response = client.get(f"/wallet/return?session_id={session_id}", follow_redirects=False)
    assert response.headers["location"].endswith("message=payment_failed")
    assert "$0.00" in client.get("/wallet").text


def test_a_paid_session_for_some_other_amount_is_not_a_top_up(browser) -> None:
    client, stripe = browser
    session_id = paid_session(stripe, 1234)
    client.get(f"/wallet/return?session_id={session_id}")
    assert "$0.00" in client.get("/wallet").text


def test_someone_elses_paid_session_cannot_fund_this_wallet(browser) -> None:
    """The session carries our account id; a leaked id is not a gift."""
    client, stripe = browser
    session_id = paid_session(stripe, 1000, reference="google-sub-other")
    response = client.get(f"/wallet/return?session_id={session_id}", follow_redirects=False)
    assert response.headers["location"].endswith("message=payment_failed")
    assert "$0.00" in client.get("/wallet").text


def test_a_session_id_that_is_not_one_is_never_sent_to_stripe(browser) -> None:
    """The id is pasted into an API path; a fabricated one must not get that far."""
    client, stripe = browser
    for candidate in ("../refunds", "cs_1/../../v1/refunds", "not-a-session"):
        response = client.get(
            "/wallet/return", params={"session_id": candidate}, follow_redirects=False
        )
        assert response.headers["location"].endswith("message=payment_failed")
    assert stripe.reads == []


def test_an_unknown_session_id_is_a_failure_not_a_credit(browser) -> None:
    client, _ = browser
    response = client.get("/wallet/return?session_id=cs_made_up", follow_redirects=False)
    assert response.headers["location"].endswith("message=payment_failed")
    assert "$0.00" in client.get("/wallet").text


def test_a_refund_is_requested_and_waits_for_the_operator(browser) -> None:
    client, stripe = browser
    session_id = paid_session(stripe, 1000)
    client.get(f"/wallet/return?session_id={session_id}")

    # U8: the money leaves the spendable balance on one POST, so the form
    # asks first (the app's one data-confirm handler).
    page = client.get("/wallet").text
    assert 'data-confirm="Request $10.00 back?' in page

    response = client.post("/wallet/refund", follow_redirects=False)
    assert response.headers["location"].endswith("message=refund_requested")
    # Asking for the money does not move it through Stripe; the operator does.
    assert stripe.refunds == []
    page = client.get("/wallet").text
    assert "$0.00" in page
    assert "Waiting for the operator" in page


def test_a_test_mode_refund_is_sent_back_immediately(browser) -> None:
    """With a sandbox key the customer does not wait for the operator."""
    client, stripe = browser
    stripe.test_mode = True
    session_id = paid_session(stripe, 1000)
    client.get(f"/wallet/return?session_id={session_id}")

    response = client.post("/wallet/refund", follow_redirects=False)
    assert response.headers["location"].endswith("message=refund_sent")
    assert stripe.refunds == [(f"pi_{session_id}", 1000)]
    requests = client.app.state.container.wallet.refund_requests(SUB)  # type: ignore[attr-defined]
    assert len(requests) == 1 and requests[0].status == "processed"

    page = client.get("/wallet").text
    assert "Sent back to the card" in page
    assert "Refund sent back to the card" in page
    assert "$0.00" in page

    # A second click cannot send the same money twice.
    again = client.post("/wallet/refund", follow_redirects=False)
    assert again.headers["location"].endswith("message=nothing_to_refund")
    assert stripe.refunds == [(f"pi_{session_id}", 1000)]


def test_a_failed_test_mode_refund_stays_pending_for_the_operator(browser) -> None:
    client, stripe = browser
    stripe.test_mode = True
    stripe.fail_refund = True
    session_id = paid_session(stripe, 1000)
    client.get(f"/wallet/return?session_id={session_id}")

    response = client.post("/wallet/refund", follow_redirects=False)
    assert response.headers["location"].endswith("message=refund_pending")
    assert len(stripe.refunds) == 1
    requests = client.app.state.container.wallet.refund_requests(SUB)  # type: ignore[attr-defined]
    assert len(requests) == 1 and requests[0].status == "requested"
    assert "card_declined" in requests[0].note

    page = client.get("/wallet?message=refund_pending").text
    assert "Waiting for the operator" in page
    assert "It is still pending, and the operator will send it for you." in page
    # The money was not credited back: the pending request still holds it.
    assert "$0.00" in page


def test_a_test_mode_refund_cannot_be_processed_again_by_the_operator(
    settings, provider, stripe
) -> None:
    stripe.test_mode = True
    with wallet_app(settings, provider, stripe, operator_sub=SUB) as (client, fake):
        session_id = paid_session(fake, 1000)
        client.get(f"/wallet/return?session_id={session_id}")
        client.post("/wallet/refund")
        assert fake.refunds == [(f"pi_{session_id}", 1000)]

        refund_id = client.app.state.container.wallet.refund_requests(SUB)[0].id  # type: ignore[attr-defined]
        client.post(f"/admin/refunds/{refund_id}/process")
        assert fake.refunds == [(f"pi_{session_id}", 1000)]
        page = client.get("/admin/status").text
        assert "Sent back to the card" in page


def test_with_nothing_in_the_wallet_a_book_is_refused_before_it_renders(browser) -> None:
    client, _ = browser
    # A picture is bought before it is drawn, so the wallet needs the portrait's
    # 15¢ to see one; it is the book's 99¢ that is still missing.
    cast(Any, client.app).state.container.wallet.fund(
        SUB,
        amount_cents=15,
        session_id="cs_one_portrait",
        payment_id="pi_one_portrait",
        description="Test top-up",
    )
    portrait = client.post(
        "/api/cartoonify",
        files={"photo": ("me.png", make_photo_bytes(), "image/png")},
        data={"story": "jack_and_the_beanstalk", "photo_gender": "boy"},
    )
    assert portrait.status_code == 201, portrait.text
    response = client.post(
        "/api/book/start",
        data={
            "story": "jack_and_the_beanstalk",
            "generation_id": portrait.json()["generation_id"],
        },
    )
    assert response.status_code == 402, response.text
    assert "$0.99" in response.json()["detail"]


def test_a_funded_book_is_charged_when_its_pdf_is_written(browser) -> None:
    client, stripe = browser
    client.get(f"/wallet/return?session_id={paid_session(stripe, 1000)}")
    portrait = client.post(
        "/api/cartoonify",
        files={"photo": ("me.png", make_photo_bytes(), "image/png")},
        data={"story": "jack_and_the_beanstalk", "photo_gender": "boy"},
    )
    start = client.post(
        "/api/book/start",
        data={
            "story": "jack_and_the_beanstalk",
            "photo_gender": "boy",
            "generation_id": portrait.json()["generation_id"],
        },
    )
    assert start.status_code == 201, start.text
    book_id = start.json()["book_id"]

    deadline = time.monotonic() + 60
    status = ""
    while time.monotonic() < deadline:
        status = client.get(f"/api/book/{book_id}").json()["status"]
        if status in {"complete", "failed"}:
            break
        time.sleep(0.05)
    assert status == "complete"

    page = client.get("/wallet").text
    # $10, less the portrait's picture and the book's fee.
    assert "$8.86" in page
    assert "Book" in page
    assert "\u2212$0.99" in page
    assert "\u2212$0.15" in page


class _StallingProvider(RecordingProvider):
    """Draws the first few pictures, then holds every call until released."""

    name = "stalling"

    def __init__(self, free_calls: int) -> None:
        super().__init__()
        self._free = free_calls
        self._lock = threading.Lock()
        self.release = threading.Event()

    def generate(self, request: ImageRequest) -> GeneratedImage:
        with self._lock:
            self._free -= 1
            held = self._free < 0
        if held:
            self.release.wait(timeout=30)
        return super().generate(request)


def _status_when(client: TestClient, book_id: str, done, timeout: float = 60) -> dict:
    deadline = time.monotonic() + timeout
    status: dict = {}
    while time.monotonic() < deadline:
        status = client.get(f"/api/book/{book_id}").json()
        if done(status):
            return status
        time.sleep(0.05)
    raise AssertionError(f"book never got there: {status.get('status')}")


def test_a_book_a_restart_interrupts_resumes_and_is_charged_once(
    settings: Settings, stripe: FakeStripe, caplog: pytest.LogCaptureFixture
) -> None:
    """A deploy mid-render pauses the book; the next boot finishes it.

    The pages finished before the restart are kept, the rest are drawn by the
    new process, and the wallet pays for one book, not two.
    """
    provider = _StallingProvider(free_calls=5)  # the portrait, then four pictures
    with wallet_app(settings, provider, stripe) as (client, _):
        client.get(f"/wallet/return?session_id={paid_session(stripe, 1000)}")
        portrait = client.post(
            "/api/cartoonify",
            files={"photo": ("me.png", make_photo_bytes(), "image/png")},
            data={"story": "jack_and_the_beanstalk", "photo_gender": "boy"},
        )
        start = client.post(
            "/api/book/start",
            data={
                "story": "jack_and_the_beanstalk",
                "photo_gender": "boy",
                "generation_id": portrait.json()["generation_id"],
            },
        )
        assert start.status_code == 201, start.text
        book_id = start.json()["book_id"]
        before = _status_when(
            client,
            book_id,
            lambda status: sum(page["status"] == "done" for page in status["pages"]) >= 3,
        )
        kept = {
            page["number"]: page["src"] for page in before["pages"] if page["status"] == "done"
        }
        container = client.app.state.container
    # The first process has stopped, its book paused rather than failed.
    provider.release.set()
    paused = container.book_store.load_status(book_id)
    assert paused is not None
    assert paused["status"] == "rendering", paused.get("error")

    caplog.set_level(logging.INFO)
    with wallet_app(settings, provider, stripe) as (client, _):
        final = _status_when(
            client, book_id, lambda status: status["status"] in {"complete", "failed"}
        )
        assert final["status"] == "complete", final.get("error")
        assert all(page["status"] == "done" for page in final["pages"])
        # The pages finished before the restart were not drawn again: the
        # same picture, at the same version.
        after = {page["number"]: page["src"] for page in final["pages"]}
        assert {number: after[number] for number in kept} == kept
        page = client.get("/wallet").text
    assert page.count("\u2212$0.99") == 1
    assert "$8.86" in page  # $10, less the portrait and the one fee
    resumed = [
        record.getMessage()
        for record in caplog.records
        if "book.resumed id=" in record.getMessage()
    ]
    assert len(resumed) == 1 and f"id={book_id}" in resumed[0]
    assert "lost_pictures=" in resumed[0]


def test_the_wallet_page_pages_and_filters_the_ledger(settings, provider, stripe) -> None:
    """S5: fifty rows a page, narrowed by kind and by book before it is read."""
    with wallet_app(settings, provider, stripe) as (client, fake):
        session_id = paid_session(fake, 1000)
        client.get(f"/wallet/return?session_id={session_id}")
        wallet = client.app.state.container.wallet  # type: ignore[attr-defined]
        for index in range(60):
            wallet.charge_picture(
                SUB,
                reference=f"picture:book{index % 3}:job:{index}",
                description=f"Page {index + 1} — $0.15",
            )

        first = client.get("/wallet").text
        assert "Page 1 of 2" in first
        assert first.count('class="wallet-amount') == 50
        assert "Older" in first and "Newer" not in first

        second = client.get("/wallet?page=2").text
        assert "Page 2 of 2" in second
        assert second.count('class="wallet-amount') == 11
        assert "Newer" in second and "Older" not in second

        # The type filter is a condition the store applies, and the count it
        # reports is the filtered one.
        pictures = client.get("/wallet?kind=picture").text
        assert "60 matching" in pictures
        assert pictures.count('class="wallet-amount') == 50
        # The top-up is a credit; no credit row is on a pictures-only page.
        assert 'class="wallet-amount credit"' not in pictures

        # Twenty pictures for each book: one page, no pager.
        book = client.get("/wallet?book=book1").text
        assert "20 matching" in book
        assert book.count('class="wallet-amount') == 20
        assert "Page 1 of 2" not in book

        # A page past the end (an old link) shows the last page, not nothing;
        # a page that is not a number shows the first rather than a 422.
        past = client.get("/wallet?page=99").text
        assert "Page 2 of 2" in past and past.count('class="wallet-amount') == 11
        mangled = client.get("/wallet?page=two")
        assert mangled.status_code == 200
        assert "Page 1 of 2" in mangled.text


def test_the_wallet_has_no_page_without_an_identity(settings: Settings, provider) -> None:
    """The password fallback has no person, so it has no wallet."""
    app = create_app(settings, provider=provider)
    with TestClient(app) as client:
        assert client.get("/wallet", follow_redirects=False).status_code == 404


def test_the_operator_processes_a_refund_once(settings, provider, stripe, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="app.routes.wallet")
    with wallet_app(settings, provider, stripe, operator_sub=SUB) as (client, fake):
        session_id = paid_session(fake, 1000)
        client.get(f"/wallet/return?session_id={session_id}")
        client.post("/wallet/refund")

        # The log keeps it too: the operator's dashboard is where a warning
        # like this is seen when nobody has the admin page open.
        waiting = [r for r in caplog.records if "operator.refund_waiting" in r.getMessage()]
        assert len(waiting) == 1, [r.getMessage() for r in caplog.records]

        admin = client.get("/admin/status").text
        assert "Refund requests" in admin
        assert "Waiting to be sent" in admin
        # W4: the page starts with the queue, because nothing else tells the
        # operator a refund is waiting for them.
        assert 'id="refunds-waiting"' in admin
        assert "1 refund waiting to be sent back" in admin
        # And on every page the operator opens, not only that one.
        assert 'id="refunds-badge"' in client.get("/").text
        # W7's alert list carries it too, so the page and the log agree.
        assert 'id="operator-alerts"' in admin
        assert "refunds_waiting" in admin
        # The queue names the person, not their internal sign-in id.
        queue = admin.split('id="refunds"', 1)[1].split("</section>", 1)[0]
        assert "Shai" in queue
        assert SUB not in queue
        refund_id = client.app.state.container.wallet.refund_requests(SUB)[0].id  # type: ignore[attr-defined]

        done = client.post(f"/admin/refunds/{refund_id}/process", follow_redirects=False)
        assert done.status_code == 303
        assert done.headers["location"] == "/admin/status?notice=refunded#refunds"
        assert fake.refunds == [(f"pi_{session_id}", 1000)]

        # A second click cannot send the same money twice.
        client.post(f"/admin/refunds/{refund_id}/process")
        assert fake.refunds == [(f"pi_{session_id}", 1000)]
        page = client.get("/admin/status?notice=refunded").text
        assert "The refund was sent back to the card." in page
        assert "Sent back to the card" in page


def test_only_the_operator_can_process_a_refund(settings, provider, stripe) -> None:
    with wallet_app(settings, provider, stripe, operator_sub="someone-else") as (
        client,
        fake,
    ):
        session_id = paid_session(fake, 1000)
        client.get(f"/wallet/return?session_id={session_id}")
        client.post("/wallet/refund")
        refund_id = client.app.state.container.wallet.refund_requests(SUB)[0].id  # type: ignore[attr-defined]
        response = client.post(f"/admin/refunds/{refund_id}/process", follow_redirects=False)
        assert response.status_code == 404
        assert fake.refunds == []


def test_a_failed_operator_refund_puts_the_money_back(settings, provider, stripe) -> None:
    with wallet_app(settings, provider, stripe, operator_sub=SUB) as (client, fake):
        session_id = paid_session(fake, 1000)
        client.get(f"/wallet/return?session_id={session_id}")
        client.post("/wallet/refund")
        refund_id = client.app.state.container.wallet.refund_requests(SUB)[0].id  # type: ignore[attr-defined]
        fake.fail_refund = True

        done = client.post(f"/admin/refunds/{refund_id}/process", follow_redirects=False)
        assert done.headers["location"] == "/admin/status?notice=refund_failed#refunds"
        page = client.get("/wallet").text
        assert "$10.00" in page
        assert "Failed" in page
        admin = client.get("/admin/status").text
        assert "Failed — money returned to the wallet" in admin
