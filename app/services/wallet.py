"""Accounts and money: a ledger, a balance, and refunds.

Every account has a wallet. The wallet is a list of signed transactions, not a
stored balance: the balance is their sum. That is the only shape in which the
transaction-history page and the balance can never disagree, and it makes every
movement auditable — what it was, when, and which book or Stripe session caused
it.

The rules:

* **One picture book is one document, and one document costs 99¢.** The start
  endpoint checks the balance first, so nobody starts a long render they cannot
  pay for, and the fee is actually taken when the finished PDF is written — a
  book that never produces a document is never charged. A book and its fee are
  tied together by the book id in the transaction's `reference`, which also
  makes the charge idempotent: the same book cannot be charged twice. That fee
  includes every picture the book draws for itself: its cover and its story
  pages.
* **A picture drawn after that costs 15¢.** A portrait, an extra candidate, a
  page or cover redrawn on request or the pictures of a face swap are work
  beyond the book, and each one is charged as it is about to be drawn. If the
  balance cannot cover it the picture is not drawn, and the job stops with its
  finished pictures kept — never a ledger that has gone negative.
* **A refund is requested, then processed.** Requesting moves the money out of
  the spendable balance immediately and records a pending request. Processing
  sends it back through Stripe, one funding payment at a time, oldest first,
  and marks the request done. If Stripe refuses, the money goes back into the
  wallet — a failed refund must cost the visitor nothing.
* **Funding is credited only from a paid Stripe session**, keyed by the session
  id, so a refreshed success page or a double-click cannot fund twice.

`WalletStore` is the ledger contract; `db_wallet_store.py` implements it against
the database, and `Wallet` here is the business logic that uses it.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from app.pricing import PICTURE_PRICE_CENTS
from app.services.payments import PaymentProvider

__all__ = [
    "CURRENCY",
    "DOCUMENT_PRICE_CENTS",
    "FUNDING_AMOUNTS_CENTS",
    "MAX_TOPUP_CENTS",
    "PICTURE_PRICE_CENTS",
    "DuplicateTransaction",
    "InsufficientFunds",
    "OutOfFunds",
    "RefundRequest",
    "Wallet",
    "WalletError",
    "WalletStore",
    "WalletTransaction",
    "format_cents",
    "is_offered_topup",
    "topup_for_shortfall",
]

logger = logging.getLogger(__name__)

#: One picture book — cover, nineteen story pages, the About page and the PDF —
#: is the "document", and this is its price.
DOCUMENT_PRICE_CENTS = 99

#: What the top-up form offers. Closed set, like every other amount a visitor
#: can choose: no free-text amount reaches Stripe.
FUNDING_AMOUNTS_CENTS = (500, 1000, 2000)

#: The bounds of a top-up sized to one purchase (A7): a printed copy costs more
#: than the largest preset, so its page offers "add the difference" instead of
#: two trips to Stripe. Whole dollars, so the amount reads cleanly on a card
#: statement; at least the smallest preset, which also clears Stripe's minimum.
TOPUP_STEP_CENTS = 100
MAX_TOPUP_CENTS = 20000


def topup_for_shortfall(shortfall_cents: int) -> int:
    """The top-up that covers `shortfall_cents`: whole dollars, never under $5.

    0 when nothing is short. Raises ValueError above `MAX_TOPUP_CENTS`, which
    no price this app sets can reach; a bug must not become a large charge.
    """
    if shortfall_cents <= 0:
        return 0
    rounded = -(-shortfall_cents // TOPUP_STEP_CENTS) * TOPUP_STEP_CENTS
    amount = max(rounded, FUNDING_AMOUNTS_CENTS[0])
    if amount > MAX_TOPUP_CENTS:
        raise ValueError(f"a {amount}-cent top-up is over the {MAX_TOPUP_CENTS}-cent limit")
    return amount


def is_offered_topup(amount_cents: int) -> bool:
    """Whether a paid Checkout amount is one this app could have asked for.

    A preset, or a whole-dollar purchase-sized amount within the bounds. The
    return route still checks the session belongs to the account; this only
    keeps an amount the app never offers from being credited.
    """
    if amount_cents in FUNDING_AMOUNTS_CENTS:
        return True
    return (
        FUNDING_AMOUNTS_CENTS[0] <= amount_cents <= MAX_TOPUP_CENTS
        and amount_cents % TOPUP_STEP_CENTS == 0
    )


CURRENCY = "usd"

# Transaction kinds. Kept as strings in storage so a ledger written today is
# readable forever, and so a human reading the JSON knows what it is.
KIND_FUNDING = "funding"
KIND_CHARGE = "charge"
KIND_PICTURE = "picture"
KIND_PICTURE_REFUND = "picture_refund"
#: A printed copy: printing, shipping and the copy itself, charged once when
#: the print order is placed. A failed provider submission is reversed with
#: `KIND_PRINT_REFUND`, so the account is never left paying for nothing.
KIND_PRINT = "print"
KIND_PRINT_REFUND = "print_refund"
KIND_REFUND = "refund"
KIND_REFUND_REVERSAL = "refund_reversal"
#: Test credit for the fixed class account: spendable like a top-up, but not a
#: card payment, so it is never refundable to a card and never enters the
#: funding payments a refund is sent against.
KIND_TEST_CREDIT = "test_credit"

REFUND_REQUESTED = "requested"
REFUND_PROCESSING = "processing"
REFUND_PROCESSED = "processed"
REFUND_FAILED = "failed"


class WalletError(RuntimeError):
    """Something about this money movement is not allowed."""


class InsufficientFunds(WalletError):
    """The account cannot cover the charge."""


class DuplicateTransaction(WalletError):
    """This exact movement has already been recorded."""


class OutOfFunds(Exception):
    """A book's next picture could not be paid for, so the job stops here.

    Carries the sentence the book page shows: what the picture cost, what the
    balance is, and that the pictures already made were kept. Raised by the
    per-picture payment a render is handed; the runner treats it as "stop and
    keep what exists", never as a page that failed on its own.
    """


@dataclass(frozen=True, slots=True)
class WalletTransaction:
    """One line of the ledger: money in (positive) or out (negative)."""

    id: str
    owner: str
    amount_cents: int
    kind: str
    description: str
    reference: str | None
    payment_id: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class RefundRequest:
    """A request to send money back, and what happened to it."""

    id: str
    owner: str
    amount_cents: int
    status: str
    provider_refund_ids: tuple[str, ...] = ()
    created_at: str = ""
    processed_at: str | None = None
    note: str = ""


class WalletStore:
    """The persistence contract: append to the ledger, read it back."""

    def balance_cents(self, owner: str) -> int:
        raise NotImplementedError

    def transactions(self, owner: str) -> list[WalletTransaction]:
        """Every transaction, oldest first (the order a ledger is read in)."""
        raise NotImplementedError

    def history_page(
        self,
        owner: str,
        *,
        kinds: Sequence[str] | None = None,
        book_id: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[WalletTransaction], int]:
        """One page of the ledger, newest first, and how many rows match.

        Narrowed before it is paged, in the store, so a long-lived account's
        history page reads fifty rows rather than the whole ledger.
        """
        raise NotImplementedError

    def book_references(self, owner: str) -> list[str]:
        """The distinct book references in the ledger (`book:<id>`,
        `picture:<id>:…`), for the history's book filter."""
        raise NotImplementedError

    def add(
        self,
        *,
        owner: str,
        amount_cents: int,
        kind: str,
        description: str,
        reference: str | None = None,
        payment_id: str | None = None,
    ) -> WalletTransaction:
        """Append one movement.

        Raises:
            DuplicateTransaction: when `reference` was already used for this
                owner and kind. Callers treat that as "already applied".
        """
        raise NotImplementedError

    def refunds(self, owner: str) -> list[RefundRequest]:
        """This account's refund requests, newest first."""
        raise NotImplementedError

    def all_refunds(self, *, limit: int = 100) -> list[RefundRequest]:
        """Every account's refund requests, newest first. Operator use only."""
        raise NotImplementedError

    def save_refund(self, request: RefundRequest) -> None:
        raise NotImplementedError

    def get_refund(self, refund_id: str) -> RefundRequest | None:
        raise NotImplementedError

    def claim_refund(self, refund_id: str) -> bool:
        """Move a `requested` refund to `processing`, exactly once.

        Returns whether this caller won the claim. That is what stops two
        clicks — or two requests — from sending the same money back twice.
        """
        raise NotImplementedError

    def finish_refund(
        self,
        refund_id: str,
        *,
        status: str,
        provider_refund_ids: Sequence[str],
        note: str,
    ) -> None:
        raise NotImplementedError


class Wallet:
    """The account's money rules, over any `WalletStore`.

    One process-level lock serialises the read-then-write pairs (check the
    balance, then debit it). A multi-process deployment would need the same
    guarantee in the store; Render runs one web process, and the wallet's
    amounts are small enough that this is the honest implementation for it.
    """

    def __init__(
        self,
        store: WalletStore,
        *,
        price_cents: int = DOCUMENT_PRICE_CENTS,
        picture_price_cents: int = PICTURE_PRICE_CENTS,
    ) -> None:
        self._store = store
        self.price_cents = price_cents
        self.picture_price_cents = picture_price_cents
        # Re-entrant: `request_refund` holds the lock while calling the
        # refundable-amount helper, which takes it again.
        self._lock = threading.RLock()

    # --- reading ---------------------------------------------------------------

    def balance_cents(self, owner: str) -> int:
        return self._store.balance_cents(owner)

    def can_afford_document(self, owner: str) -> bool:
        return self.balance_cents(owner) >= self.price_cents

    def history(self, owner: str) -> list[WalletTransaction]:
        """The whole ledger, newest first. The history page pages it instead."""
        return list(reversed(self._store.transactions(owner)))

    def history_page(
        self,
        owner: str,
        *,
        kinds: Sequence[str] | None = None,
        book_id: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[WalletTransaction], int]:
        """One page of the ledger, newest first, and the matching row count."""
        return self._store.history_page(
            owner, kinds=kinds, book_id=book_id, limit=limit, offset=offset
        )

    def history_books(self, owner: str) -> list[str]:
        """The book ids this account has ledger rows for, once each."""
        return self._store.book_references(owner)

    def refund_requests(self, owner: str) -> list[RefundRequest]:
        return self._store.refunds(owner)

    def all_refund_requests(self, *, limit: int = 100) -> list[RefundRequest]:
        """Every refund request, for the operator's queue."""
        return self._store.all_refunds(limit=limit)

    def get_refund(self, refund_id: str) -> RefundRequest | None:
        return self._store.get_refund(refund_id)

    def refundable_cents(self, owner: str) -> int:
        """How much can genuinely go back to the card right now.

        Two caps, both real: the spendable balance (money already spent on a
        book cannot be refunded by asking again), and the part of the funding
        payments Stripe has not already refunded.
        """
        with self._lock:
            return min(
                self._store.balance_cents(owner),
                sum(remaining for _, remaining in self._funding_remaining(owner)),
            )

    # --- funding ---------------------------------------------------------------

    def ensure_test_credit(self, owner: str, *, target_cents: int) -> WalletTransaction | None:
        """Top a test account up to `target_cents` with non-refundable credit."""
        with self._lock:
            gap = target_cents - self._store.balance_cents(owner)
            if gap <= 0:
                return None
            transaction = self._store.add(
                owner=owner,
                amount_cents=gap,
                kind=KIND_TEST_CREDIT,
                description=f"Test credit — {format_cents(gap)}",
                reference=f"test-credit:{uuid.uuid4().hex}",
            )
        logger.info("wallet.test_credit owner=%s cents=%d", owner, gap)
        return transaction

    def fund(
        self,
        owner: str,
        *,
        amount_cents: int,
        session_id: str,
        payment_id: str,
        description: str,
    ) -> tuple[WalletTransaction, bool]:
        """Credit a paid Stripe session once.

        Returns the transaction and whether it was newly created. A duplicate
        is not an error here: it is the refreshed success page doing its job.
        """
        if amount_cents <= 0:
            raise WalletError("A top-up has to be a positive amount.")
        try:
            transaction = self._store.add(
                owner=owner,
                amount_cents=amount_cents,
                kind=KIND_FUNDING,
                description=description,
                reference=session_id,
                payment_id=payment_id,
            )
        except DuplicateTransaction:
            existing = next(
                (
                    entry
                    for entry in self._store.transactions(owner)
                    if entry.kind == KIND_FUNDING and entry.reference == session_id
                ),
                None,
            )
            if existing is None:  # pragma: no cover - the store said so, then lost it
                raise
            return existing, False
        logger.info(
            "wallet.funded owner=%s cents=%d session=%s", owner, amount_cents, session_id
        )
        return transaction, True

    # --- the document fee ------------------------------------------------------

    def charge_document(
        self, owner: str, *, book_id: str, title: str, require_funds: bool = True
    ) -> WalletTransaction:
        """Take the document fee for a book, once.

        Called when the finished PDF is written, so the fee is tied to a
        document that actually exists; a book that never finishes is never
        charged. The start endpoint checks the balance first so a visitor is
        warned before a long render, but that check is a courtesy: this call is
        what keeps the ledger true, and `require_funds=False` lets a render
        that was already paid for in the check finish even if the balance moved
        while it ran (the account then owes the difference, and the next book
        is refused).

        Raises:
            InsufficientFunds: when `require_funds` is true and the balance
                cannot cover one document.
        """
        reference = f"book:{book_id}"
        with self._lock:
            for entry in self._store.transactions(owner):
                if entry.kind == KIND_CHARGE and entry.reference == reference:
                    return entry
            if require_funds and self._store.balance_cents(owner) < self.price_cents:
                raise InsufficientFunds(
                    f"A book costs {format_cents(self.price_cents)} and the balance "
                    f"is {format_cents(self._store.balance_cents(owner))}."
                )
            transaction = self._store.add(
                owner=owner,
                amount_cents=-self.price_cents,
                kind=KIND_CHARGE,
                description=f'Book "{title}" — the finished picture book (PDF)',
                reference=reference,
            )
        logger.info(
            "wallet.charged owner=%s book=%s cents=%d", owner, book_id, self.price_cents
        )
        return transaction

    # --- a printed copy --------------------------------------------------------

    def charge_print(
        self, owner: str, *, reference: str, description: str, amount_cents: int
    ) -> WalletTransaction:
        """Take one print order's price, once, if the balance covers it.

        `reference` is `print:<order id>`, so a page refresh or a repeated
        submit cannot charge twice. The amount is the quote the customer saw,
        not a recomputed one.
        """
        if amount_cents <= 0:
            raise WalletError("A printed copy has to cost something.")
        with self._lock:
            for entry in self._store.transactions(owner):
                if entry.kind == KIND_PRINT and entry.reference == reference:
                    return entry
            balance = self._store.balance_cents(owner)
            if balance < amount_cents:
                raise InsufficientFunds(
                    f"A printed copy costs {format_cents(amount_cents)} and the "
                    f"balance is {format_cents(balance)}."
                )
            transaction = self._store.add(
                owner=owner,
                amount_cents=-amount_cents,
                kind=KIND_PRINT,
                description=description,
                reference=reference,
            )
        logger.info("wallet.print_charged owner=%s cents=%d", owner, amount_cents)
        return transaction

    def refund_print(
        self, owner: str, *, reference: str, description: str, amount_cents: int
    ) -> WalletTransaction:
        """Put a print charge back after the provider refused the job.

        Idempotent by the reference's `:refund` suffix, so a retried failure
        cannot credit twice.
        """
        if amount_cents <= 0:
            raise WalletError("A print refund has to be a positive amount.")
        with self._lock:
            try:
                return self._store.add(
                    owner=owner,
                    amount_cents=amount_cents,
                    kind=KIND_PRINT_REFUND,
                    description=description,
                    reference=reference,
                )
            except DuplicateTransaction as exc:
                raise WalletError("That print refund was already recorded.") from exc

    # --- pictures drawn on request ---------------------------------------------

    def charge_picture(
        self, owner: str, *, reference: str, description: str, count: int = 1
    ) -> WalletTransaction:
        """Take the price of `count` pictures, once, if the balance covers it.

        Called as each requested picture is about to be drawn (a portrait, a
        redrawn page or cover, a face swap's pages). `reference` names the draw
        that caused it, so a job retried with the same reference is not charged
        twice.

        Raises:
            InsufficientFunds: when the balance cannot cover the pictures. The
                caller draws nothing and stops, keeping the pictures already
                made: a redraw is a purchase, not a debt.
        """
        if count < 1:
            raise WalletError("A picture charge needs at least one picture.")
        amount = self.picture_price_cents * count
        with self._lock:
            for entry in self._store.transactions(owner):
                if entry.kind == KIND_PICTURE and entry.reference == reference:
                    return entry
            balance = self._store.balance_cents(owner)
            if balance < amount:
                raise InsufficientFunds(
                    f"{count} picture{'s' if count != 1 else ''} cost "
                    f"{format_cents(amount)} and the balance is "
                    f"{format_cents(balance)}."
                )
            transaction = self._store.add(
                owner=owner,
                amount_cents=-amount,
                kind=KIND_PICTURE,
                description=description,
                reference=reference,
            )
        logger.info(
            "wallet.picture_charged owner=%s pictures=%d cents=%d",
            owner,
            count,
            amount,
        )
        return transaction

    def refund_picture(
        self, owner: str, *, reference: str, description: str, count: int = 1
    ) -> WalletTransaction | None:
        """Give back pictures that were paid for but never drawn.

        A provider that answers a three-candidate request with one picture is
        the case this exists for. `reference` is the charge's, so the refund is
        idempotent too and cannot credit the same pictures twice.
        """
        if count < 1:
            return None
        amount = self.picture_price_cents * count
        with self._lock:
            for entry in self._store.transactions(owner):
                if entry.kind == KIND_PICTURE_REFUND and entry.reference == reference:
                    return entry
            transaction = self._store.add(
                owner=owner,
                amount_cents=amount,
                kind=KIND_PICTURE_REFUND,
                description=description,
                reference=reference,
            )
        logger.info(
            "wallet.picture_refunded owner=%s pictures=%d cents=%d",
            owner,
            count,
            amount,
        )
        return transaction

    # --- refunds ---------------------------------------------------------------

    def request_refund(self, owner: str, *, amount_cents: int | None = None) -> RefundRequest:
        """Take `amount_cents` (or everything refundable) out of the balance.

        The debit happens here, with the request, so the same money cannot be
        requested twice while the request is waiting to be processed.
        """
        with self._lock:
            available = self.refundable_cents(owner)
            amount = available if amount_cents is None else amount_cents
            if amount <= 0:
                raise WalletError("There is nothing to refund yet.")
            if amount > available:
                raise WalletError(
                    f"At most {format_cents(available)} can be refunded right now."
                )
            request = RefundRequest(
                id=uuid.uuid4().hex,
                owner=owner,
                amount_cents=amount,
                status=REFUND_REQUESTED,
                created_at=_now(),
            )
            self._store.add(
                owner=owner,
                amount_cents=-amount,
                kind=KIND_REFUND,
                description=f"Refund requested — {format_cents(amount)} back to the card",
                reference=f"refund-request:{request.id}",
            )
            try:
                self._store.save_refund(request)
            except Exception:
                # The debit landed but the request did not. Put the money back
                # rather than leaving it spent on nothing; a second failure to
                # write is beyond saving here, and the log is the operator's
                # clue.
                self._store.add(
                    owner=owner,
                    amount_cents=amount,
                    kind=KIND_REFUND_REVERSAL,
                    description=(
                        "Refund could not be recorded — "
                        f"{format_cents(amount)} returned to your balance"
                    ),
                    reference=f"refund-reversal:{request.id}",
                )
                raise
        logger.info(
            "wallet.refund_requested owner=%s cents=%d id=%s", owner, amount, request.id
        )
        return request

    def process_refund(
        self,
        owner: str,
        refund_id: str,
        provider: PaymentProvider,
        *,
        keep_pending_on_failure: bool = False,
    ) -> RefundRequest:
        """Send a requested refund through Stripe, one funding payment at a time.

        With `keep_pending_on_failure`, a failure before any money reached the
        card puts the request back in the operator's queue rather than failing
        it. The debit stays in the ledger, so the money is still reserved and
        the operator's retry can send it exactly once. A partial failure (one
        funding payment sent, the next refused) still takes the safe path: the
        unsent part returns to the wallet and the request is marked failed.
        """
        request = self._store.get_refund(refund_id)
        if request is None or request.owner != owner:
            raise WalletError("No refund request with that id.")
        if request.status != REFUND_REQUESTED:
            return request
        if not self._store.claim_refund(refund_id):
            current = self._store.get_refund(refund_id)
            return current if current is not None else request

        refund_ids: list[str] = []
        outstanding = request.amount_cents
        try:
            with self._lock:
                remaining = self._funding_remaining(owner)
            for payment_id, available in remaining:
                if outstanding <= 0:
                    break
                portion = min(outstanding, available)
                if portion <= 0 or not payment_id:
                    continue
                refund = provider.refund(payment_intent=payment_id, amount_cents=portion)
                refund_ids.append(str(refund.id))
                outstanding -= int(refund.amount_cents)
            if outstanding > 0:
                raise WalletError("Stripe had no funding payment left to refund that amount.")
        except Exception as exc:
            if keep_pending_on_failure and not refund_ids:
                # Nothing reached the card. Leave the request pending for the
                # operator and keep the debit: the money is still reserved.
                self._store.finish_refund(
                    refund_id,
                    status=REFUND_REQUESTED,
                    provider_refund_ids=(),
                    note=_safe_note(exc),
                )
                logger.warning(
                    "wallet.refund_pending owner=%s id=%s reason=%s",
                    owner,
                    refund_id,
                    type(exc).__name__,
                )
                pending = self._store.get_refund(refund_id)
                return pending if pending is not None else request
            # Only the part that never reached the card goes back. When the
            # first funding payment refunded and the second was refused,
            # reversing the whole request would credit the first half twice.
            unrecovered = max(0, outstanding)
            if unrecovered:
                self._store.add(
                    owner=owner,
                    amount_cents=unrecovered,
                    kind=KIND_REFUND_REVERSAL,
                    description=(
                        f"Refund could not be completed — "
                        f"{format_cents(unrecovered)} returned to your balance"
                    ),
                    reference=f"refund-reversal:{refund_id}",
                )
            self._store.finish_refund(
                refund_id,
                status=REFUND_FAILED,
                provider_refund_ids=refund_ids,
                note=_safe_note(exc),
            )
            logger.warning(
                "wallet.refund_failed owner=%s id=%s reason=%s",
                owner,
                refund_id,
                type(exc).__name__,
            )
            failed = self._store.get_refund(refund_id)
            return failed if failed is not None else request

        self._store.finish_refund(
            refund_id,
            status=REFUND_PROCESSED,
            provider_refund_ids=refund_ids,
            note="",
        )
        logger.info(
            "wallet.refunded owner=%s id=%s cents=%d payments=%s",
            owner,
            refund_id,
            request.amount_cents,
            ",".join(refund_ids) or "-",
        )
        processed = self._store.get_refund(refund_id)
        return processed if processed is not None else request

    # --- internals -------------------------------------------------------------

    def _funding_remaining(self, owner: str) -> list[tuple[str, int]]:
        """Each funding payment and what is left of it, oldest first.

        Only *processed* refund requests consume a funding payment: a request
        that is still pending has taken the money out of the wallet balance,
        but the card refund has not happened yet, and a failed one was put
        back. The order is first-in-first-out — the top-up that has been on
        the account longest goes back first, which is also how the Stripe
        dashboard presents it.
        """
        fundings = [
            (entry.payment_id or "", entry.amount_cents)
            for entry in self._store.transactions(owner)
            if entry.kind == KIND_FUNDING
        ]
        already_refunded = sum(
            request.amount_cents
            for request in self._store.refunds(owner)
            if request.status == REFUND_PROCESSED
        )
        remaining: list[tuple[str, int]] = []
        consumed = 0
        for payment_id, amount in fundings:
            taken = max(0, min(amount, already_refunded - consumed))
            consumed += taken
            remaining.append((payment_id, amount - taken))
        return remaining


def format_cents(cents: int) -> str:
    """`-99` → `-\u2212$0.99`; `500` → `$5.00`."""
    sign = "\u2212" if cents < 0 else ""
    whole, part = divmod(abs(cents), 100)
    return f"{sign}${whole}.{part:02d}"


def _safe_note(exc: BaseException) -> str:
    """A one-line, secret-free reason for the history page."""
    text = str(exc) or type(exc).__name__
    return text[:200]


def _now() -> str:
    return datetime.now(UTC).isoformat()
