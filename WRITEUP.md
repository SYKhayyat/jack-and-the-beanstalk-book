# Storybook Studio: write-up

Upload one photo of a child and get a picture book starring them: *Jack and the
Beanstalk* or *Little Red Riding Hood*, 20 story pages. Read it on the site,
download the PDF, or order a printed copy (sandbox only, nothing is printed).

- Live: <https://book.siachshai.online/> (AI reviewer: sign in at `/grader`)
- Code: <https://github.com/SYKhayyat/jack-and-the-beanstalk-book>
- Sample book: [`docs/sample-book.pdf`](docs/sample-book.pdf)

## How a book is made

1. The photo becomes one cartoon portrait, which the parent approves.
2. Every page is drawn from that portrait, so the child looks the same
   throughout.
3. Each picture is checked automatically and redrawn if it fails.
4. The finished book gets a cover naming the star, a copyright page and an
   About Me back cover, whose text is validated.
5. To print, the owner reviews and approves the PDF, gives a delivery address,
   sees the total and places the order with Lulu's sandbox.

**Nothing is drawn twice.** Uploading a photo that a saved book was made from
returns the portrait already drawn, whichever account uploads it. A new book
then copies every page whose story, look and faces match one already drawn:
changing the name or the About page keeps them all, and changing one family
member redraws only the pages they are on. "Just draw it again" asks for a new
drawing. Only pictures are copied, never a name or any words, and pictures that
only passed as a best effort are not reused.

## Business model

Everything is paid from a wallet topped up through Stripe (test mode).

| What | Price |
| --- | ---: |
| One picture drawn on request (portrait, redraw) | $0.15 |
| A digital book | $0.99 |
| Printed paperback | $17.99 plus shipping at cost |
| Printed hardcover | $29.99 plus shipping at cost |

## Cost and margin

**Digital book.** Picture generation measured **$0.45–$0.73** per book (the
last real book: 25 image calls, $0.454). Stripe takes about 9¢ of the $0.99
when the wallet is topped up $5 at a time. That leaves **about 17–45¢ a
book**. The portrait's 15¢ is charged on top. An early run averaged $1.58 a
book, which would lose money at $0.99. Retry budgets and a per-book cost alert
are there to stop that happening again. A book that reuses earlier pictures
costs much less to make and sells for the same $0.99.

**Printed copy**, using the conservative $1.58 generation cost:

| | Paperback | Hardcover |
| --- | ---: | ---: |
| Price | $17.99 | $29.99 |
| Total cost (generation, printing, card fee) | $11.43 | $18.89 |
| Margin | **$6.56 (36.5%)** | **$11.10 (37.0%)** |

The full tables are in
[`docs/print-business-model.md`](docs/print-business-model.md), and how
printing works (including what has not been checked) is in
[`docs/print-write-up.md`](docs/print-write-up.md).

## Tracking money

The wallet page shows each user's transaction history. Every model call is
recorded against its book with its cost, and the operator's status page shows
the spend per book and the average.

## Privacy

These are children's photos. Books belong to one account, are deleted after a
set time, and can be deleted by their owner at once. See the site's privacy
page.
