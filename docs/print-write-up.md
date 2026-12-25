# Print it and ship it: what I built

The app can turn a finished picture book into a **printed, bound book posted
to the buyer's address**, using Lulu's Print API in its **sandbox**. Lulu
prints nothing, ships nothing and charges nothing. A sandbox order is a real
API call to `api.sandbox.lulu.com`. With the default `mock` provider, the
order is recorded locally instead.

## The flow

1. A book finishes, and its page offers **Order a printed copy**.
2. **Read, then choose an edition.** The print page shows the reading PDF and
   two choices: the shape (8.5 × 8.5 in square, 8.5 × 11 in US Letter or
   11 × 8.5 in wide) and the binding (hardcover $29.99 or paperback $17.99). The owner presses
   **"I've reviewed this book — continue."**
3. **Approval builds the print files** (A1). These are an interior at the
   edition's trim plus a 0.125 in bleed, and a separate cover spread sized by
   Lulu for the real page count. Approval records the reading PDF's hash and
   the hash of each print file. An edit afterwards clears the approval.
4. **Address, then quote** (A6). The owner enters the address, including the
   phone number the carrier needs. Lulu prices one copy to that address, and
   the page shows the edition, the shipping (Lulu's price, passed on at cost)
   and the total. If the wallet is short, it offers to add exactly the
   difference (A7).
5. **Place.** The app takes the total from the wallet, sends Lulu the job
   with our order id as `external_id`, and records Lulu's job number.

**Nothing is sent before approval.** The API enforces this, not just the
template. Every step refuses without a matching approval, and the service
checks the PDF hash again when the order is placed.

**One approval places one copy.** Before the wallet is charged, the approval
is claimed with a single conditional update (`approved` → `placing`). The
charge is keyed by order id. A double click, a retried POST or a second tab
cannot buy two copies. If a claim is left behind by a crashed request, it can
be taken over after 15 minutes. The order is then looked up at Lulu before
anything is sent again.

## When Lulu's answer is lost (A4)

* **Lulu refuses**, or cannot be reached at all: nothing was printed, so the
  charge is refunded at once and the order is marked failed.
* **The answer is lost** (a timeout, a dropped connection, a 5xx, or an
  unexpected bug): the job may exist. The order becomes **unknown**. The
  money stays charged, and there is no automatic refund. The page offers two
  buttons:
  * **Try again** first looks the order up at Lulu by `external_id`. If Lulu
    has it, the order is marked placed. If not, it is sent once more.
  * **Cancel and refund** also looks first. If Lulu has the job, the order
    stays placed. If not, the money goes back to the wallet, once.

## The files the printer gets

| File | What it holds |
| --- | --- |
| Interior | copyright page, 20 story pages, "The End", About Me, then blank pages up to the binding's minimum (24 hardcover, 32 paperback) and an even count (A2) |
| Cover | one spread: the About Me picture on the back, a plain spine, and the cover art with the title and **"starring &lt;child&gt;"** on the front |

Pictures go in at full resolution. Art whose shape differs from the trim is
letterboxed on the book's cream paper, never cropped (A11).

Lulu fetches the files by URL. Each link is signed in its own scope
(`print-file`) and names one order, one file and its SHA-256. It serves only
those exact bytes (A3). A print link is not a share link, and a share link is
not a print link.

## What the child types is checked

`app/moderation.py` checks the child's name and every printed About Me field
**before a book starts**, and **again before a print order is placed**:

- A name must look like a name, and it cannot be an insult or an epithet.
- The About Me text cannot contain profanity, slurs, sexual words, threats,
  email addresses, links or phone numbers.

## The price

See [`print-business-model.md`](print-business-model.md) for the full table.
Before shipping:

* hardcover $29.99 (24 interior pages), costing $18.89, for a **$11.10
  (37.0%)** margin;
* paperback $17.99 (32 interior pages), costing $11.43, for a **$6.56
  (36.5%)** margin.

How the price is built, step by step:

1. **Printing** is Lulu's wholesale price for the package: a base fee
   ($10.98 hardcover, $2.16 paperback) plus 21.48¢ a page. The trim does not
   change it. The page count is the binding's minimum, since a book is 23
   pages of content padded with blanks.
2. **Generation** is the average model spend measured for one book in Run 1
   (the `review-log.md` addendum): $1.58, the figure the code's
   `GENERATION_COST_CENTS` holds. Books measured since cost less — **$0.45 to
   $0.73** each — and the last real generated book (Dec 7) used 25 image calls
   for **$0.454**. The Run 1 figure is kept in the table because it is the
   planning case the code prints; it is the conservative one.
3. **Payment processing** is Stripe's 2.9% + 30¢ on what the buyer is charged.
4. **Shipping** is Lulu's quote for the buyer's address minus the printing
   line, charged at cost. It moves the margin only by Stripe's cut on it:
   at $4.99 shipping the paperback margin is $6.41, at $12.99 it is $6.18.

The figures above are planning numbers from Lulu's published spec sheet. A
real order is priced by Lulu's quote, and the quote is stored on the order.
`test_the_business_model_math_is_the_write_up_math` computes these figures
from `app/services/print/` and fails if this page or the business-model page
prints different ones.

## Why it is safe

The only print host in the code is `SANDBOX_BASE_URL =
"https://api.sandbox.lulu.com"`, and it is a constant, not a setting. The
default provider is `mock`, and `PRINT_PROVIDER=off` hides the feature. The
Lulu adapter is tested with `httpx.MockTransport`, so the suite proves the
payloads without a network call or a credential.

## How to demo it

- **With no setup:** `PRINT_PROVIDER=mock` (the default). The whole flow
  works. The page says **Test mode**, shipping is a fixed table ($4.99 US,
  $8.99 Canada and Mexico, $12.99 elsewhere), and the order number starts
  `mock-`.
- **With Lulu's sandbox:**
  1. Create an account at <https://developers.sandbox.lulu.com>.
  2. Copy the client key and secret from **API Keys**.
  3. Set `PRINT_PROVIDER=lulu`, `LULU_CLIENT_KEY` and `LULU_CLIENT_SECRET`.
     `LULU_CONTACT_EMAIL` is optional and falls back to `MAIL_FROM`.

  Jobs then appear in the sandbox dashboard.
- The app will not start with `PRINT_PROVIDER=lulu` unless both keys are set.

## Validation: what was checked, and what was not

**Checked against Lulu's sandbox (2026-11-15):**

- The square and US Letter editions, in both bindings, passed Lulu's own
  file validation (status NORMALIZED) at the edition's trim plus 0.125 in
  bleed (audit 11-15, P2/P3).
- Lulu's spec sheet says perfect bound starts at 20 pages; the sandbox's
  validator refused anything under 32. The paperback minimum is 32 in the
  code, and the price above is for 32 pages.
- The cover spread is sized by Lulu's `/cover-dimensions/` for the real page
  count, not by our own spine formula.

**Checked before any order is sent:**

- An approval exists and the reading PDF's hash still matches it.
- The name and every printed About Me field pass the content screen.
- The address is complete (with the phone number the carrier needs) and Lulu
  can quote it; an address it cannot quote is refused before payment.
- The wallet holds the quoted total, or the buyer tops up exactly the
  difference.

**Not yet checked:**

- A full quote → place → job-in-dashboard run against the sandbox from the
  deployed app. The tests cover it with `httpx.MockTransport`; the 11-15
  audit stopped before pressing "continue".
- The 11 × 8.5 in wide editions, added after that audit, have not been
  through Lulu's file validation yet.
- A physical proof copy. The sandbox prints nothing, so colour, the gloss
  cover and the letterboxing on cream paper have not been seen on paper.
- `docs/sample-book.pdf` shows the real layout and cover, but its twenty story
  pages are the mock artist's labelled demo pictures. It was made offline so
  that no image call was paid for.

## Verification

- `ruff check app tests` and `mypy app` are clean.
- `tests/test_print_orders.py` covers:
  - every edition's file sizes;
  - the quote and the single charge;
  - an edit clearing the approval;
  - the moderation refusal;
  - the refund on a refusal;
  - unknown orders after a lost answer or a bug;
  - retry and cancel, with Lulu holding the job and without it;
  - the double-submit claim and the short-wallet hand-back;
  - the print-file links;
  - the business-model math;
  - the Lulu adapter: token caching, cover size, the quote split, the job
    payload, timeouts and 5xx answers as uncertain, refusals and refused
    connections as errors.
- `tests/test_print_topup.py` covers topping up to the quoted total.
- No paid API call was made while building this.
