# Comparison: what people found and what the AI reviews found

*Filled in from the raw export read in full:
<https://docs.google.com/document/d/13NJpjAzMl1sLZqIpKSs0qCQF76DDY5kNBSFL9bTLPn8>.
Review-by-review summaries are in [responses.md](responses.md). The shape follows
[comparison-template.md](comparison-template.md).*

**Read this first.** There are two sets: **ten blocks of page notes from people**
(nine numbered lists and one "Looks fine") and **eleven AI reviews**. Neither was
asked the eight survey questions, and the AI reviews were ad-hoc chats with
different roles about two different books, not the planned ten personas. So the
comparison below is by finding, not by question.

## What is being compared

| | People | AI set |
| --- | --- | --- |
| Who | Ten blocks of notes; no names or recruitment details recorded (not the CloudResearch study, which was not run) | Eleven unnamed/partly named AI chats, each with a different persona or standard; not the ten frozen personas of [ai-persona-plan.md](ai-persona-plan.md) |
| What they saw | Not recorded; the notes name the giant, beans and harp of this story | Nine saw the first book (21-page PDF); two saw an earlier book with a 24-year-old star |
| What they were asked | [engage-survey.md](engage-survey.md) — eight questions (**never asked**) | Free-form "evaluate / audit / critique" prompts, in persona; **not** the eight questions |
| What the set is for | Reader reactions | Method probe |
| Cost | Not recorded in the export | Not recorded in the export |

## How the comparison is scored

Neither set answered in the survey's form, so there are no counts for Q1–Q8.
Findings are counted instead: how many of the ten people blocks and of the eleven
AI reviews named each one.

The one scored outputs in the export are a letter grade (review 4: **B-**) and
three numeric likeness scores (review 8: **9.5 / 9 / 8.8 out of 10**). Both are
single reviewers' judgements with no scale shared between them, so they are
recorded, not averaged.

## Section 1 — What both sets agreed on

| Finding | People (10 blocks) | AI set (11 reviews) |
| --- | --- | --- |
| The child's look changes page to page (kippah, beard, hair, shirt) | 4 | 5 reviews: 2, 4, 5, 6, 9 |
| The beans look wrong: glowing, overlapping, miscounted | 4 | 4 reviews: 2, 3, 5, 6 |
| Extra, missing or malformed hands and fingers | 4 | 6 reviews: 1, 2, 3, 4, 9, 10 |
| The mother's expression, age or head covering is off | 4 | 5 reviews: 2, 4, 5, 6, 7 |
| The harp changes size or makes no physical sense | 3 | 5 reviews: 1, 2, 4, 7, 10 |
| The chopping page and the fall do not follow (missing hen and harp, giant falls up) | 2 | 4 reviews: 5, 6, 7, 10 |
| Text cuts off heads, or the text layout is poor | 1 | 3 reviews: 2, 5, 6 |

## Section 2 — What people caught that the AI reviews missed

| What people said | The fix it implies |
| --- | --- |
| Door hinges on the wrong side, two door handles, a knocker on the inside | One fixed door design |
| Chair legs confused with table legs | Check furniture on the plate before approving it |
| A rope on the giant's arm in one scene and not the next | Pin the giant's costume |
| The bread looks fake; the pots are too small | Check props on the plate before approving it |

The owner's own notes add two corrections to the AI reviews: page 3 *was*
illustrated (the upload had failed to render it), and the cow had horns
throughout.

## Section 3 — What the AI reviews caught that people did not

| What the AI reviews said | The fix it implies |
| --- | --- |
| The child's glasses change frame shape and colour between pages | One frame shape and colour, pinned on every page |
| The hen is realistic on page 11 and a smooth toy on page 19 (review 7) | One fixed hen design |
| The last page is raw metadata lines with no art (reviews 2, 5) | An About Me back page (done) |
| The giant is staged identically on four pages (review 7) | Vary the staging |

## Section 4 — Where the AI method needs fixing before it is used again

| Problem, with the evidence | Change to the method |
| --- | --- |
| A failed page in the upload became a confident P0 finding in five reviews (reviews 2, 3, 4, 9, 11, per the owner's notes) | Check the artefact before the prompt: confirm every page is present and legible, and discard any report that claims a whole page is blank |
| The role prompts invited exaggeration ("mission-critical", "grouchy ... not fair", "grouchy and you are upset") and produced verdicts from "Grade B-" to "REJECTED" on the same book | Keep one neutral standard for every persona; a role may change what a reviewer notices, not whether it is fair |
| One reviewer stated a false finding (the cow's horns) and the owner had to correct it | Require page-and-evidence for each finding; have a second pass confirm before acting |
| Two different books were reviewed in one set (reviews 10–11 are the 24-year-old's book) | Freeze one book for the whole run, as [ai-persona-plan.md](ai-persona-plan.md) already requires |
| No reviewer was asked the eight survey questions, so none of the answers can be compared with a human set | Copy the eight questions verbatim, as the plan requires |
| No scores or counts, and no cost record | Record per-reviewer answers against the same scales, and the spend |
| Several reviewers had a wrong premise about which photo was which character (owner's note to review 1) | State the casting unambiguously in the brief |

## Section 5 — What changed in the app because of the feedback

Checked against `git log` and the current prompt file. Commits are named by hash
so each change can be traced.

| Feedback finding | What changed | Where |
| --- | --- | --- |
| Beans glowing, wrong count, wrong look | The five beans are pinned as real seeds in five named colours with "no glow, no halo"; the old man's palm holds them | `app/prompts.toml` (the props sheet), commit `07b4126` "pin the five beans to the old man's palm" |
| Extra limbs, extra fingers, merged hands, unfocused eyes | A negative contract: exactly two arms and two legs, every hand five fingers, eyes in focus, no seams; wrong counts are a review failure | `app/prompts.toml` (negative block and `wrong_counts`), tests pin it |
| Glasses, head covering and beard drifting | Signature-features rule: one frame shape, one colour, one covering worn the same way, kept on every page; portrait is the anchor | `app/prompts.toml` rule, commit `3465b52` "glasses stay with their owner" |
| Harp scale and strings | One lap harp with silver strings and a leather strap, carried on the back; "no hand sinks into the harp's strings" | `app/prompts.toml` (props sheet and Jack's page rules) |
| Hen and harp missing at the chopping page | The chopping page's plate is required to contain both the hen and the harp; the props sheet fixes one hen design, "never toy-like" | `app/prompts.toml` (`the-axe` plate place list; hen description) |
| Beanstalk falls high in the sky, stump missing | The fall page's plate is required to have the stump in its ring and the cut stalk still hinged to it | `app/prompts.toml` (`the-fall` plate places; `cut_stalk`, `stump`) |
| Cottage, castle, spoon and room changing between pages | One fixed design per place and prop: the cottage's door and knocker, exactly three towers, a spoon with one bowl and one handle, the kitchen's layout | `app/prompts.toml` (props sheet); plate pipeline commits `d269ded`, `46fa513` |
| Cow hornless then horned | One fixed cow with "small short horns" on every page | `app/prompts.toml` (props sheet and page rule) |
| Text in white boxes over the art, informal font | Story text is set in a band below the art; the PDF carries real text in a book typeface | to-do "Text must never hide the story"; measured in `review-log.md` Run 2 ("real PDF text in Literata, in the band below the art") |
| Raw metadata lines on the last page | The book is a 24-page PDF: cover, copyright page, 20 story pages, The End, About Me back cover with the star's details and a content screen | `docs/print-write-up.md`; to-do entries for the cover, copyright page and About Me |
| Page-level drift instead of one likeness per page | The page is now a pre-approved empty plate with the star drawn into it, rather than every page drawn from references | commits `d78e16c`, `35ba19d`, `9e31f64`; `app/prompts.toml` `[plate_common...]` |
| A book lost when the server restarted mid-render | Books resume after a restart; database and object-store work kept off the event loop; memory ceiling work | commits `a6e4a20`, `eab797c`, `88e7205`, `79a0206`, `32d184d` |

## Section 6 — What is still open

- **Nobody has answered the survey.** The eight-question survey
  ([engage-survey.md](engage-survey.md)) and the Connect runbook
  ([cloudresearch-setup.md](cloudresearch-setup.md)) exist but were never run.
  Running them is the only way to fill the template as designed.
- **No persona harness run.** The eleven ad-hoc reviews cannot be counted as the
  ten frozen personas; [ai-persona-plan.md](ai-persona-plan.md) is still design
  only.
- **The reviews have not been repeated against the current book.** Every finding
  above was about books made before the fixes in Section 5, so "fixed" means
  "changed in the prompt or pipeline", not "re-reviewed and confirmed".
- **The 60-second target is not yet met.** A real Red Riding Hood book on
  25 December 2026, run on a laptop, took 84 s: three pages failed review and
  their redraws took 33 to 57 s each.
- **Cost.** That book cost $0.48 in image, review and screening calls, against
  $1.58 in Run 1. The planning figure in the print docs still uses $1.58.
- **The prompt-level fixes still need one real-API visual pass** to confirm the
  pictures keep them (to-do UAT items).

## The one-paragraph summary for the class

The record holds ten blocks of page notes from people and eleven AI reviews;
neither set answered the eight survey questions. Both point at the same core
faults: a child and mother who change between pages, odd beans, bad hands and a
harp that resizes. People also caught set details the AI reviews passed over,
such as door hardware and furniture legs.
Most of these have since been changed in the app (Section 5), though the book
has not been re-reviewed by either set.
The next step is to put the current book in front of people with the eight
survey questions.
