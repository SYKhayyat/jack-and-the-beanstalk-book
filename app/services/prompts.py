"""Prompt construction.

This module is the app's actual intellectual core. The API call is trivial;
deciding *what to say* is the work. The words themselves live in
``app/prompts.toml`` so they can be edited and reviewed without touching code;
what stays here is the logic that chooses which line applies and joins them.

The pipeline runs two passes:

1. `build_cartoon_prompt` — stylise the uploaded photo into a cartoon portrait,
   applying every user setting. The output is the identity anchor.

Passing the original photo alongside the cartoon portrait in pass 2 gives the
model two independent anchors on the same face, which is the single biggest
lever on "does this look like the person".
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from app.books import SEEDS
from app.models import CartoonSettings, CartoonStyle, RejectionFeedback, Scene
from app.models.book import BookPage
from app.models.settings import (
    ApparentAge,
    AspectRatio,
    CharacterGender,
    Expression,
    HairColour,
    HairStyle,
    LikenessStrength,
    Outfit,
    PhotoGender,
    PortraitBackground,
    SkinTone,
)
from app.models.story import StoryEdition
from app.prompt_data import prompt_text
from app.services.template_store import Slot

__all__ = [
    "NEGATIVE_PROMPT_TAIL",
    "STANDING_NEGATIVE",
    "book_cast_sheet",
    "book_name_for",
    "build_book_page_prompt",
    "build_cartoon_prompt",
    "build_cast_portrait_prompt",
    "build_cover_prompt",
    "build_figure_edit_prompt",
    "build_fix_edit_prompt",
    "build_plate_edit_prompt",
    "render_book_page",
    "star_look",
]

_DATA = prompt_text()

#: Gemini takes three reference images. A plate edit spends one on the plate,
#: so at most two character anchors (the star's face included) go with it.
MAX_PLATE_ANCHORS = 2

_BOOK: dict[str, object] = _DATA["book"]

# Fixed scaffolding around the variable parts; ``{braces}`` are filled at build
# time. Kept as templates so the labels live in the data file too.
_ASSEMBLY: dict[str, str] = _DATA["assembly"]

# Kept in one place so every pass rejects the same failure modes: text artefacts
# (which would fight the caption) and extra people (which would break identity).
NEGATIVE_PROMPT_TAIL: str = _DATA["negative"]["tail"]

# The standing negative block: the last paragraph of every image prompt.
STANDING_NEGATIVE: str = _DATA["negative"]["standing"]

# Every map below is keyed by the enum's value. Iterating the enum (rather than
# reading the TOML keys directly) is what makes a missing entry fail at import:
# the comprehension raises a KeyError the moment a setting has no wording.
_STYLE_DESCRIPTIONS: dict[CartoonStyle, str] = {
    style: _DATA["styles"][style.value] for style in CartoonStyle
}

_ASPECT_HINTS: dict[AspectRatio, str] = {
    ratio: _DATA["aspect_hints"][ratio.value] for ratio in AspectRatio
}

_AGE_DESCRIPTIONS: dict[ApparentAge, str] = {
    age: _DATA["ages"][age.value] for age in ApparentAge
}

_GENDER_DESCRIPTIONS: dict[CharacterGender, str] = {
    gender: _DATA["genders"][gender.value] for gender in CharacterGender
}

_PRONOUNS: dict[PhotoGender, dict[str, str]] = {
    gender: _DATA["pronouns"][gender.value] for gender in PhotoGender
}

_SKIN_DESCRIPTIONS: dict[SkinTone, str] = {
    tone: _DATA["skins"][tone.value] for tone in SkinTone
}

# Background descriptions for the portrait pass only. See PortraitBackground
# for why these never reach the scene prompt. Without these the enum value
# itself would be interpolated, and the model would be asked to wear
# "storybook_tunic".
_OUTFIT_DESCRIPTIONS: dict[Outfit, str] = {
    outfit: _DATA["outfits"][outfit.value] for outfit in Outfit
}

_HAIR_STYLE_DESCRIPTIONS: dict[HairStyle, str] = {
    style: _DATA["hair_styles"][style.value] for style in HairStyle
}

_HAIR_COLOUR_DESCRIPTIONS: dict[HairColour, str] = {
    colour: _DATA["hair_colours"][colour.value] for colour in HairColour
}

_EXPRESSION_DESCRIPTIONS: dict[Expression, str] = {
    expression: _DATA["expressions"][expression.value] for expression in Expression
}

_PORTRAIT_BACKGROUNDS: dict[PortraitBackground, str] = {
    background: _DATA["portrait_backgrounds"][background.value]
    for background in PortraitBackground
}

_LIKENESS_EMPHASIS: dict[LikenessStrength, str] = {
    strength: _DATA["likeness"][strength.value] for strength in LikenessStrength
}

# The cartoon-vs-real dial, sampled at each intensity from 1 to 10. Written out
# rather than interpolated so each step has human-vetted language behind it —
# the alternative, a numeric formula, produced mush at the middle values.
_INTENSITY_DESCRIPTIONS: dict[int, str] = {
    int(step): text for step, text in _DATA["intensity"].items()
}

# The same dial as book pages read it: how graphic the rendering is *inside*
# the book's one fixed style. The portrait bands describe a photograph being
# stylised ("keep the photograph almost intact" at 1 to 3), which contradicts the
# page's own "nothing photorealistic" rule, so book pages never use them.
_BOOK_INTENSITY_DESCRIPTIONS: dict[int, str] = {
    int(step): text for step, text in cast("dict[str, str]", _BOOK["intensity"]).items()
}

_PHOTOREAL: dict[str, str] = _DATA["photoreal"]


@dataclass(frozen=True, slots=True)
class _StoryWording:
    """A story's own prompt text: its style, its props and places, its rules."""

    style: str
    page_world: str
    page_rules: tuple[str, ...]


def _story_wording(key: str, section: Mapping[str, object]) -> _StoryWording:
    rules = section.get("page_rules", [])
    if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
        raise KeyError(f"[stories.{key}].page_rules must be a list of sentences")
    return _StoryWording(
        # The story's one fixed style sentence: `style` holds the *key* of a
        # shared [styles] entry, so portrait and pages read the identical
        # wording from one place. A book never changes style mid-story.
        style=_STYLE_DESCRIPTIONS[CartoonStyle(str(section["style"]))],
        page_world=str(section["page_world"]),
        page_rules=tuple(rules),
    )


# Every story the app can make has its wording, or the import fails: a story
# whose pages would be prompted with another tale's props must fail at boot.
_STORIES: dict[str, _StoryWording] = {
    seed.key: _story_wording(seed.key, _DATA["stories"][seed.key]) for seed in SEEDS
}

# The portrait pass's wording for a photographed cast member, keyed by cast
# key, comes from the story's bible (`CastMember.portrait`): a page with no
# reference photo must say so, while that pass has exactly one photograph and
# must never deny it.


def book_cast_sheet(story: StoryEdition, supplied: Iterable[str] = ()) -> str:
    """The character bible: identical text on every page of the same book.

    Heading, every supporting character's pinned look in bible order, then one
    book-level note naming who has a reference photo. `supplied` is the set of
    cast keys the uploader attached a photo to; the same book always builds
    the same string. The star is not listed: the identity block and the
    reference images are who the star is.
    """
    assembly = cast("dict[str, str]", _BOOK["assembly"])
    chosen = set(supplied)
    supplied_members = [member for member in story.photoable_cast if member.key in chosen]
    if supplied_members:
        photo_note = assembly["cast_photos"].format(
            names=", ".join(member.label for member in supplied_members)
        )
    else:
        photo_note = assembly["cast_photos_none"]
    looks = "\n".join(
        member.look_with_photo if member in supplied_members else member.look
        for member in story.supporting_cast
    )
    return assembly["cast_sheet"].format(cast_looks=looks, photo_note=photo_note)


def _reference_map(
    story: StoryEdition,
    character_photos: Iterable[str],
    photo_only: frozenset[str] = frozenset(),
    *,
    star_in_picture: bool = True,
) -> str:
    """The per-page reference order, matching the images sent with this call.

    The child is sent as one image, the approved portrait, on every page
    (the photograph only for a book made before there was a portrait): the one
    picture the reviewer and the judge hold every page to. A supporting face
    kept without a cartoon (`photo_only`, by cast key) is its photograph alone.
    A page the child is not in sends no image of the child.
    """
    if not star_in_picture:
        entries: list[str] = []
    elif "" in photo_only:
        entries = ["1) the child's photograph"]
    else:
        entries = ["1) the child's approved cartoon portrait"]
    position = len(entries) + 1
    for name in character_photos:
        label = story.cast[name].label
        if name in photo_only:
            entries.append(f"{position}) {label}'s photograph")
            position += 1
            continue
        entries.append(f"{position}) {label}'s cartoon portrait")
        entries.append(f"{position + 1}) {label}'s photograph")
        position += 2
    if not entries:
        return ""
    return cast("dict[str, str]", _BOOK["assembly"])["reference_images"].format(
        entries="; ".join(entries)
    )


def _intensity_text(intensity: int) -> str:
    return _INTENSITY_DESCRIPTIONS[max(1, min(10, intensity))]


def _book_intensity_text(intensity: int) -> str:
    """The dial's wording on a book page: graphic-ness inside the fixed style.

    Deliberately not falling back to the portrait bands: a missing band is a
    data bug that would put "keep the photograph almost intact" on a page, and
    `tests/test_book_prompts.py` fails if any band is missing.
    """
    return _BOOK_INTENSITY_DESCRIPTIONS[max(1, min(10, intensity))]


def _photoreal_keywords(intensity: int) -> str:
    """Terms to suppress as the dial turns away from photorealism."""
    if intensity <= 3:
        return ""
    if intensity <= 5:
        return _PHOTOREAL["soft"]
    return _PHOTOREAL["strong"]


def _accessory_directives(settings: CartoonSettings) -> list[str]:
    accessories: dict[str, str] = _DATA["accessories"]
    if settings.keep_glasses:
        glasses = accessories["keep_glasses"]
    else:
        glasses = accessories["remove_glasses"]
    if settings.keep_facial_hair:
        facial_hair = accessories["keep_facial_hair"]
    else:
        facial_hair = accessories["remove_facial_hair"]
    return [glasses, facial_hair]


def book_name_for(settings: CartoonSettings, story: StoryEdition) -> str:
    """The default star name for this story and the photo's gender answer.

    This is what a blank name resolves to, everywhere a name is shown: Jack or
    Jane in Jack's tale, Red in Red's.
    """
    return story.default_name(settings.effective_gender)


def _substitutions(
    settings: CartoonSettings, name: str, *, picture: bool = False
) -> dict[str, str]:
    """The name and pronouns the prose is written with.

    `picture` is for text an image model reads. When the child is drawn as the
    photo shows them (`CharacterGender.MATCH`), the photo decides what the
    child looks like, so the picture text carries no gender of its own: every
    pronoun becomes the name ("Tester's head", never "his head"). The answer to
    "boy or girl?" only picks the book's printed pronouns. Run 1 (2026-11-11)
    set "boy" on a girl's photo, and "he / his" in every prompt pulled the
    pages towards a short-haired boy.
    """
    if picture and settings.character_gender is CharacterGender.MATCH:
        possessive = "the child's" if name == "the child" else f"{name}'s"
        neutral = {
            "subject": name,
            "object": name,
            "possessive": possessive,
            "reflexive": name,
        }
        capitalised = {
            key.capitalize(): value[:1].upper() + value[1:] for key, value in neutral.items()
        }
        return {"name": name, **neutral, **capitalised}
    pronouns = _PRONOUNS[settings.effective_gender]
    capitalised = {key.capitalize(): value.capitalize() for key, value in pronouns.items()}
    return {"name": name, **pronouns, **capitalised}


def scene_for(page: BookPage, settings: CartoonSettings, *, prompt_name: str) -> Scene:
    """Just the page's scene, its name and pronoun placeholders filled.

    For a caller that needs what the picture shows (the reviewer's brief), not
    the whole rendered page with its story text.
    """
    return page.scene.formatted(_substitutions(settings, prompt_name, picture=True))


def render_book_page(
    page: BookPage, settings: CartoonSettings, *, prompt_name: str, picture: bool = False
) -> BookPage:
    """Fill a book page's name/pronoun placeholders for the chosen child.

    `picture` fills them for an image prompt instead of the printed page (see
    `_substitutions`).
    """
    return page.formatted(_substitutions(settings, prompt_name, picture=picture))


def _star_outfit(story: StoryEdition, settings: CartoonSettings, name: str) -> str:
    """What the star wears: the story's costume when it has one, else the pick.

    Jack's tale dresses the child in the visitor's own outfit; Red's dresses
    them in the red hood, whatever the outfit picker said.
    """
    costume = story.star_member.costume
    if costume:
        return costume.format(**_substitutions(settings, name, picture=True))
    return _OUTFIT_DESCRIPTIONS[settings.outfit]


def _story_lines(story: StoryEdition, settings: CartoonSettings, prompt_name: str) -> str:
    """The whole book's story, one labelled line per page.

    The lines come from the pages' own `beat` text — the one-line summary of
    each moment — so the story is stated once in the catalogue and never
    restated in a prompt template. Labelling them is what makes the block
    usable: the model can point at the line it is illustrating, and can see
    that the beans on one page are the "five magic beans" of another page's
    line.

    The pages' full prose is deliberately *not* shipped here. The PDF prints
    the narrative; the model needs the shape of the tale, and every call
    would otherwise carry nineteen paragraphs it does not need.
    """
    lines = []
    for page in story.pages:
        rendered = render_book_page(page, settings, prompt_name=prompt_name, picture=True)
        summary = rendered.beat or rendered.story
        lines.append(f"Page {page.number}: {summary}")
    return "\n".join(lines)


def build_book_page_prompt(
    page: BookPage,
    settings: CartoonSettings,
    *,
    story: StoryEdition,
    prompt_name: str,
    supplied_characters: Iterable[str] = (),
    character_photos: Iterable[str] = (),
    photo_only: frozenset[str] = frozenset(),
    correction: str = "",
    star_seen: str = "",
) -> str:
    """Prompt for one picture-book page.

    The book's identity contract is the same double anchor as the single-scene
    flow, plus book-specific constraints: the style sentence is fixed book
    data (worded identically in every call — a book must not change style
    mid-story), the story text is never drawn by the model because the PDF
    layer adds it, the negative tail is the book's cast-declaring variant
    rather than the single-scene one, and the character bible is carried by
    `book_cast_sheet` — the same block on every page of a book.

    The whole story goes into every page prompt, labelled by page, with the
    model told that its own page's line is the one to illustrate and that the
    other lines are context only. Showing the story is what lets a page know
    what the earlier pages established — page 3's beans are the five beans of
    page 2 — and the page-scope clause is what stops that context from being
    drawn onto the wrong page.

    The prompt is two blocks: everything identical across the book's pages
    first, then this page's own material (task line, story, reference order,
    quiet zone, scene). A book is nineteen calls carrying the same book-level
    instructions, so the invariant block is exactly what a provider's prefix
    cache can serve — and it can only do that if nothing page-specific comes
    before it.

    Args:
        page: The resolved page (callers pass the raw catalogue entry; the
            name/pronoun placeholders are filled here).
        settings: The character settings.
        story: The edition the book is made from: its pages (for the page
            count and the whole-story context), its bible and its wording.
        prompt_name: The star's name.
        supplied_characters: Cast keys that have a reference photo somewhere in
            this book. Book-level, so the cast-sheet block stays byte-identical
            across the book's pages.
        character_photos: The page's own cast members that have a photo, in the
            order their references are sent. Page-level, because the reference
            images are.
    """
    task_book = cast("dict[str, str]", _BOOK["assembly"])
    wording = _STORIES[story.key]
    page_number = page.number
    total_pages = len(story.pages)
    page = render_book_page(page, settings, prompt_name=prompt_name, picture=True)
    subs = _substitutions(settings, prompt_name, picture=True)
    # Order is deliberate, and it is two blocks rather than one list.
    #
    # Everything that is byte-identical on every page of a book comes first:
    # about 7,500 characters (roughly 1,900 tokens) of this prompt is that
    # block, and a page-specific line in front of it means no provider can ever
    # serve it from a prefix cache. One book is nineteen calls of the same
    # book-level instructions, so the invariant block is the part worth
    # caching — and it clears a 1,024-token cache floor on its own.
    #
    # Everything that changes page to page — the task line and its page
    # number, the story context, this page's reference order, its quiet zone
    # and its scene — comes after it.
    shared = [
        task_book["page_identity"],
        settings.identity_directive(),
        _LIKENESS_EMPHASIS[settings.likeness_strength],
        # What the likeness dial means on book pages, and where it loses:
        # reading as one contract with the identity pressure above it and the
        # coherence guard below it — the pair no longer sit pages apart.
        str(_BOOK["likeness_not_size"]),
        str(_BOOK["body_coherence"]),
        str(_BOOK["same_age"]).format(**subs),
        str(_BOOK["same_clothes"]),
        str(_BOOK["signature_features"]),
        str(_BOOK["same_characters"]),
        str(_BOOK["one_art_style"]),
        # The story's fixed style, injected verbatim — the same wording on
        # every page of the book by construction, and the same sentence the
        # portrait resolves to (both read the shared [styles] entry).
        _ASSEMBLY["art_style"].format(style=wording.style),
        _ASSEMBLY["composition"].format(aspect=_ASPECT_HINTS[settings.aspect_ratio]),
        task_book["stylisation"].format(
            intensity=_book_intensity_text(settings.cartoon_intensity)
        ),
        # The expression picker is left out on purpose: a page's face follows
        # its EMOTIONAL BEAT, and "a warm, happy expression" on every page
        # fought the fear and wonder beats.
        _common_character_block(
            settings,
            subs,
            _star_outfit(story, settings, prompt_name),
            include_expression=False,
        ),
        # The character bible: the same block, byte for byte, on every page of
        # this book — so no character's look is restated (and allowed to drift)
        # per page. It names every cast member; the page-scope clause below and
        # the negative tail are what keep the page to its own cast.
        book_cast_sheet(story, supplied_characters),
        # The prop and set bible: every recurring object and place designed
        # once, so no page re-describes the cottage or the harp its own way.
        wording.page_world.format(**subs),
        str(_BOOK["physics"]),
        str(_BOOK["mood_and_light"]),
        # The tale's own rules (Milky-White's coat, the giant's face).
        *(rule.format(**subs) for rule in wording.page_rules),
        # The book's own negative tail: the single-scene tail's "only the one
        # person described above" contradicts the pages that require the
        # mother, which is how the child's face got onto her.
        str(_BOOK["negative"]),
        # The single no-text rule for the whole book. It used to appear here
        # *and* on the first line of the negative tail above.
        str(_BOOK["no_text"]),
    ]
    this_page = [
        task_book["task"].format(
            page_number=page_number,
            total_pages=total_pages,
            book_title=story.title_for(subs["name"]),
            name=subs["name"],
        ),
        # The whole story, labelled by page, so the model knows which line it
        # is illustrating and what the others are for. This is also how page 3
        # learns that the beans it throws are the five of page 2.
        task_book["story_context"].format(
            story_lines=_story_lines(story, settings, prompt_name),
            page_number=page_number,
            total_pages=total_pages,
        ),
        # The exact order of the reference images sent with this call, so the
        # model can tell the child's two anchors from a character's portrait
        # and photograph. Page-level because the references are.
        _reference_map(
            story, character_photos, photo_only, star_in_picture=page.star_in_picture
        ),
        "" if page.star_in_picture else task_book["star_absent"].format(name=subs["name"]),
        star_look(settings, subs["name"], star_seen) if page.star_in_picture else "",
        task_book["full_frame"],
        *_scene_block(page.scene, page.emotion),
        correction,
        STANDING_NEGATIVE,
    ]
    return _join_sections([*shared, *this_page])


def _scene_block(scene: Scene, emotion: str) -> list[str]:
    """One scene, as the page and the cover both state it."""
    task_book = cast("dict[str, str]", _BOOK["assembly"])
    return [
        _ASSEMBLY["scene_to_draw"].format(caption=scene.caption),
        _ASSEMBLY["character_doing"].format(action=scene.subject_action),
        task_book["emotion"].format(emotion=emotion) if emotion else "",
        _ASSEMBLY["where"].format(environment=scene.environment),
        _ASSEMBLY["lighting"].format(time_of_day=scene.time_of_day),
        _ASSEMBLY["camera"].format(camera=scene.camera),
        scene.checklist,
        _show_clause(scene),
        _avoid_clause(scene),
    ]


def build_cover_prompt(
    settings: CartoonSettings,
    *,
    story: StoryEdition,
    prompt_name: str,
    correction: str = "",
    star_seen: str = "",
) -> str:
    """Prompt for the book's one cover call.

    The cover shares the book's fixed style, identity anchor and consistency
    rules so it belongs to the same book as the pages, and draws the story's
    own cover scene. Only the child has reference images on the cover; anyone
    else the scene names is drawn from the bible. The title is drawn by the
    PDF layer, never by the model, so the upper third is asked to stay calm.
    """
    task_book = cast("dict[str, str]", _BOOK["assembly"])
    wording = _STORIES[story.key]
    subs = _substitutions(settings, prompt_name, picture=True)
    name = subs["name"]
    cover = story.cover.formatted(subs)
    sections = [
        task_book["cover_task"].format(book_title=story.title_for(name), name=name),
        settings.identity_directive(),
        _LIKENESS_EMPHASIS[settings.likeness_strength],
        str(_BOOK["likeness_not_size"]),
        str(_BOOK["body_coherence"]),
        str(_BOOK["same_age"]).format(**subs),
        str(_BOOK["same_clothes"]),
        str(_BOOK["signature_features"]),
        str(_BOOK["one_art_style"]),
        _ASSEMBLY["art_style"].format(style=wording.style),
        _ASSEMBLY["composition"].format(aspect=_ASPECT_HINTS[settings.aspect_ratio]),
        task_book["stylisation"].format(
            intensity=_book_intensity_text(settings.cartoon_intensity)
        ),
        _common_character_block(settings, subs, _star_outfit(story, settings, name)),
        star_look(settings, name, star_seen),
        *_cover_cast(story, cover.cast),
        # The places and props on the cover are the book's own.
        wording.page_world.format(**subs),
        str(_BOOK["physics"]),
        *(rule.format(**subs) for rule in wording.page_rules),
        str(_BOOK["negative"]),
        str(_BOOK["no_text"]),
        *_scene_block(cover.scene, cover.emotion),
        task_book["cover_band"],
        correction,
        STANDING_NEGATIVE,
    ]
    return _join_sections(sections)


def _cover_cast(story: StoryEdition, cast_keys: Sequence[str]) -> list[str]:
    """The bible looks of anyone besides the star the cover scene names.

    The cover sends only the child's references, so everyone else on it is
    drawn from their plain look.
    """
    return [story.cast[key].look for key in cast_keys if key != story.star]


def _common_character_block(
    settings: CartoonSettings,
    substitutions: Mapping[str, str],
    outfit: str,
    *,
    include_expression: bool = True,
) -> str:
    """The lines describing *who the character is*, shared by both passes.

    `outfit` is the star's clothing line: the visitor's pick, or the story's
    costume. Book pages pass ``include_expression=False``: their faces follow
    each page's emotional beat, not the portrait's expression pick.
    """
    return " ".join(
        [
            _AGE_DESCRIPTIONS[settings.apparent_age],
            _GENDER_DESCRIPTIONS[settings.character_gender],
            _ASSEMBLY["character_name"].format(**substitutions),
            _SKIN_DESCRIPTIONS[settings.skin_tone],
            _HAIR_STYLE_DESCRIPTIONS[settings.hair_style],
            _HAIR_COLOUR_DESCRIPTIONS[settings.hair_color],
            outfit,
            *([_EXPRESSION_DESCRIPTIONS[settings.expression]] if include_expression else []),
            *_accessory_directives(settings),
        ]
    )


def build_cartoon_prompt(
    settings: CartoonSettings,
    *,
    story: StoryEdition,
    rejection: RejectionFeedback | None = None,
) -> str:
    """Prompt for pass 1: stylise the uploaded photo into a cartoon portrait.

    A retry sends the *tweaked settings*, never the previous image as a
    reference: showing a rejected portrait invites the model to converge on its
    faults rather than move away from them. `rejection` carries the user's
    ticked faults as closed-set corrections; omitting it (or passing an empty
    one) yields a first-attempt prompt, byte for byte.

    The portrait is the star of `story`: it is named with the story's default
    name, and dressed in the story's costume when the tale has one.
    """
    style_text = _STYLE_DESCRIPTIONS[settings.cartoon_style]
    name = book_name_for(settings, story)
    subs = _substitutions(settings, name, picture=True)
    retry_clauses = rejection.prompt_block() if rejection else ""
    sections = [
        _ASSEMBLY["task_cartoon"],
        settings.identity_directive(),
        _LIKENESS_EMPHASIS[settings.likeness_strength],
        _common_character_block(settings, subs, _star_outfit(story, settings, name)),
        # The pages' age lock, word for word: the portrait is the pages' face
        # authority, so a portrait that grew stubble on a child carried it
        # into every picture (audit 11-15 I8).
        str(_BOOK["same_age"]).format(**subs),
        _ASSEMBLY["stylisation"].format(intensity=_intensity_text(settings.cartoon_intensity)),
        _photoreal_keywords(settings.cartoon_intensity),
        _ASSEMBLY["art_style"].format(style=style_text),
        _ASSEMBLY["framing"],
        _PORTRAIT_BACKGROUNDS[settings.portrait_background],
        _ASSEMBLY["composition"].format(aspect=_ASPECT_HINTS[settings.aspect_ratio]),
        retry_clauses,
        NEGATIVE_PROMPT_TAIL,
        STANDING_NEGATIVE,
    ]
    return _join_sections(sections)


def build_cast_portrait_prompt(
    story: StoryEdition,
    cast_key: str,
    settings: CartoonSettings,
    *,
    rejection: RejectionFeedback | None = None,
) -> str:
    """Prompt for a photographed cast member's portrait pass.

    Deliberately not `build_cartoon_prompt`: that prompt names the child,
    their age, pronouns, hair, outfit and expression, so the mother's photo
    came back prompted as a second Jack. This one carries only the cast
    member's own look, the book's fixed style and the user's portrait dials,
    so their portrait matches the pages they appear on while staying that
    person.

    How the slot's Advanced pickers apply (issue #34): `cartoon_style` is
    ignored on purpose — a cast member exists only inside the book, so they
    are always drawn in the book's one style; `cartoon_intensity` is read
    through the book's bands, which move graphic-ness inside that style
    rather than towards a photograph; `portrait_background`, the likeness
    strength and the glasses / facial-hair switches apply as chosen.

    Raises:
        KeyError: if `cast_key` is not a photographable supporting character
            of `story`. The route refuses those before this point.
    """
    if not story.can_photograph(cast_key):
        raise KeyError(f"{story.key} has no photographable character {cast_key!r}")
    wording = _STORIES[story.key]
    retry_clauses = rejection.prompt_block() if rejection else ""
    sections = [
        _ASSEMBLY["task_cast_portrait"],
        settings.identity_directive(),
        _LIKENESS_EMPHASIS[settings.likeness_strength],
        story.cast[cast_key].portrait,
        # The slot's own glasses / facial-hair pickers (issue #34: they were
        # sent by the browser and then ignored).
        *_accessory_directives(settings),
        _ASSEMBLY["stylisation"].format(
            intensity=_book_intensity_text(settings.cartoon_intensity)
        ),
        _photoreal_keywords(settings.cartoon_intensity),
        _ASSEMBLY["art_style"].format(style=wording.style),
        _ASSEMBLY["framing"],
        _PORTRAIT_BACKGROUNDS[settings.portrait_background],
        _ASSEMBLY["composition"].format(aspect=_ASPECT_HINTS[settings.aspect_ratio]),
        retry_clauses,
        NEGATIVE_PROMPT_TAIL,
        STANDING_NEGATIVE,
    ]
    return _join_sections(sections)


def fault_phrases(faults: Sequence[str]) -> str:
    """Say a reviewer's fault names in words the model can act on.

    A retry prompt that repeats `wrong_moment, text_in_image` is asking the model
    to decode an enum. It gets plain sentences instead, joined for one line. An
    unknown name is passed through rather than dropped: a fault this file has no
    phrase for is still something a reviewer objected to.

    Public because both retry paths need it — the plate edit's own wording and
    the from-scratch prompt's `correction` — and two copies of this table would
    drift apart.
    """
    phrases = cast("Mapping[str, str]", _DATA["book"]["edit"].get("fault_phrases", {}))
    said = [phrases.get(fault, fault) for fault in faults]
    return "; ".join(said) if said else ""


#: The longest reviewer description passed on to the artist. A reviewer asked
#: for three sentences writes well under this; the cap is for one that rambles.
_FINDINGS_LIMIT = 400


def findings_line(findings: str) -> str:
    """The reviewer's own words about a failed attempt, as one prompt sentence.

    The text comes from our reviewer model, never from a visitor, but it is
    still flattened to one line, stripped of quote marks and capped, so it reads
    as a quoted description and cannot grow the prompt without bound.
    """
    flat = " ".join(findings.replace('"', "'").split())
    if not flat:
        return ""
    if len(flat) > _FINDINGS_LIMIT:
        # Cut at the last whole sentence that fits, or failing that the last
        # whole word: run 1 handed the painter "...and a differen…".
        head = flat[:_FINDINGS_LIMIT]
        end = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
        flat = head[: end + 1] if end > 0 else head.rsplit(" ", 1)[0].rstrip(",;:") + "…"
    edit = cast("Mapping[str, str]", _DATA["book"]["edit"])
    return edit["retry_findings"].format(findings=flat)


def correction_for(faults: Sequence[str], findings: str = "") -> str:
    """A retry sentence for a from-scratch picture (the plate edit has its own).

    The edit prompt says "fix these and do not touch the plate"; a composed page
    has no plate to protect, so it only needs to name what was wrong — the kinds
    of fault, then the reviewer's own description of what it saw and where.
    """
    said = fault_phrases(faults)
    if not said:
        return ""
    return " ".join(
        filter(
            None,
            (
                f"A previous attempt at this page had these problems: {said}. "
                "Do not repeat them.",
                findings_line(findings),
            ),
        )
    )


def build_plate_edit_prompt(
    page: BookPage,
    slots: Sequence[Slot],
    *,
    story: StoryEdition,
    settings: CartoonSettings,
    prompt_name: str,
    cover: bool = False,
    supplied_characters: Iterable[str] = (),
    retry_faults: Sequence[str] = (),
    retry_findings: str = "",
    star_seen: str = "",
) -> str:
    """Prompt for one edit call: paint the cast into an approved plate, acting.

    The plate is the first reference image and the plate already carries the
    place, the props, the light and the art style. So this prompt forbids
    re-composition: no props-and-places sheet, no camera or lighting lines, no
    `must_include` list and no whole-story context — each of those is an
    instruction to draw the *place*, and on an edit that is an instruction to
    change the plate.

    What it does carry is the moment: the page's caption, what the star is
    doing, the feeling, and what must not be shown. A real run without it
    (2026-11-09, OpenAI) came back with every character standing posed in the
    right place — the wolf upright in a suit beside an empty bed on the page
    where he lies in it in Grandmother's cap — and the reviewer failed 15 of 21
    pictures as the wrong moment. The moment is framed as what the characters
    do *inside* the plate, so it never reads as permission to repaint it.

    The star is first whenever the page draws them: it is the identity anchor,
    sent as the second reference image. A page the star is not in (the wolf at
    Grandmother's door before the child arrives) says so outright, because a
    picture book's painter puts its hero on every page unless told not to.

    Args:
        page: The page whose plate is being edited (raw; its name and pronoun
            placeholders are filled here from `settings`).
        slots: The plate's own slots, in cast order — exactly the ones the
            approved plate declared, so the layout cannot drift between the
            plate and the edit.
        story: The edition, for the bible's labels and looks.
        settings: The star's settings, for the pronouns the moment is told in.
        prompt_name: The star's name.
        cover: True for page 0, whose title band must stay clear.
        supplied_characters: Cast keys the visitor attached a photo to; their
            look defers to that photo for face and colouring.
        retry_faults: Faults a reviewer found in the previous attempt at this
            page, or that the owner asked to fix. Empty on a first attempt.
            Steers the re-draw at what was wrong, while saying in the same
            breath that the plate is not among the faults — otherwise a fault
            list reads as permission to change it.
        retry_findings: The reviewer's own description of the previous attempt
            (what is wrong and where), quoted after the fault list. Empty when
            no reviewer looked, or on a redraw the owner asked for.
        star_seen: The book's one description of the child, read off the
            approved portrait (`star_look`).
    """
    edit = cast("Mapping[str, str]", _DATA["book"]["edit"])
    lines = [
        edit["plate_task"],
        *_edit_body(
            page,
            slots,
            story=story,
            settings=settings,
            prompt_name=prompt_name,
            supplied_characters=supplied_characters,
            star_seen=star_seen,
            preserve=edit["preserve"],
            reference_images=edit["reference_images"],
            cover=cover,
        ),
    ]
    if retry_faults:
        lines.append(edit["retry_intro"].format(faults=fault_phrases(retry_faults)))
        lines.append(findings_line(retry_findings))
    if cover:
        lines.append(edit["cover_band"])
    lines += [edit["no_text"], edit["negative"]]
    return _join_sections(lines)


def build_fix_edit_prompt(
    page: BookPage,
    slots: Sequence[Slot],
    *,
    story: StoryEdition,
    settings: CartoonSettings,
    prompt_name: str,
    faults: Sequence[str],
    findings: str = "",
    cover: bool = False,
    supplied_characters: Iterable[str] = (),
    star_seen: str = "",
) -> str:
    """Prompt for a fix: send a nearly-right page back with what is wrong with it.

    The first reference image is the failed attempt itself, not the plate, so
    the task is "change only this" rather than "paint the cast in": what was
    right is kept instead of rolled again. The moment, the slots and the cast's
    looks are the plate edit's own, so a missing character is put back where
    the plate wants them and a wrong moment is corrected towards the page.

    `faults` is never empty: a fix with nothing to fix is a redraw, and the
    runner never asks for one. The plate's protection sentence is not sent —
    image 1 is a finished page, and the task line already says to keep it.
    """
    if not faults:
        raise ValueError("a fix needs at least one fault to fix")
    edit = cast("Mapping[str, str]", _DATA["book"]["edit"])
    fix = cast("Mapping[str, str]", _DATA["book"]["fix"])
    lines = [
        fix["task"],
        fix["wrong"].format(faults=fault_phrases(faults)),
        findings_line(findings),
        *_edit_body(
            page,
            slots,
            story=story,
            settings=settings,
            prompt_name=prompt_name,
            supplied_characters=supplied_characters,
            star_seen=star_seen,
            preserve="",
            reference_images=fix["reference_images"],
            cover=cover,
        ),
    ]
    if cover:
        lines.append(edit["cover_band"])
    lines += [edit["no_text"], edit["negative"]]
    return _join_sections(lines)


def build_figure_edit_prompt(
    page: BookPage,
    *,
    story: StoryEdition,
    settings: CartoonSettings,
    prompt_name: str,
    star_seen: str = "",
    retry_faults: Sequence[str] = (),
    retry_findings: str = "",
) -> str:
    """Prompt for a scene's crop: turn its stand-in child into this book's child.

    Image 1 is a crop of an approved scene around its stand-in
    (`figure_crop.cut`), image 2 the star's portrait. Nothing is placed, posed
    or lit here: the scene already did all of that once, so the prompt only
    swaps who the child is (face, hair and every patch of visible skin) and
    says to keep everything else, the framing included, so the drawing blends
    back where it came from. The page's feeling is given for the expression, or
    the moment on a page that has none.

    A story with a costume keeps the stand-in's clothes, which are that
    costume already. A story whose outfit the visitor picks (Jack's) drew its
    scenes in placeholder clothes, so the edit dresses the child in the pick.
    """
    figure = cast("Mapping[str, str]", _DATA["book"]["figure"])
    edit = cast("Mapping[str, str]", _DATA["book"]["edit"])
    subs = _substitutions(settings, prompt_name, picture=True)
    if story.star_member.costume:
        clothes = [figure["keep"]]
    else:
        outfit = _star_outfit(story, settings, prompt_name)
        clothes = [
            figure["redress"].format(name=prompt_name, outfit=outfit),
            figure["keep_redressed"],
        ]
    lines = [
        figure["task"].format(name=prompt_name),
        figure["replace"].format(name=prompt_name),
        star_look(settings, prompt_name, star_seen),
        _LIKENESS_EMPHASIS[settings.likeness_strength],
        *clothes,
    ]
    # The caption names the page's other characters, and the model painted them
    # into the crop (a second wolf). The feeling says what the face needs.
    if page.emotion:
        emotion = page.emotion.format(**subs)
        lines.append(figure["feeling"].format(emotion=emotion, name=prompt_name))
    else:
        lines.append(figure["moment"].format(caption=page.formatted(subs).scene.caption))
    if retry_faults:
        lines.append(figure["retry"].format(faults=fault_phrases(retry_faults)))
        lines.append(findings_line(retry_findings))
    lines += [edit["no_text"], edit["negative"]]
    return _join_sections(lines)


def _edit_body(
    page: BookPage,
    slots: Sequence[Slot],
    *,
    story: StoryEdition,
    settings: CartoonSettings,
    prompt_name: str,
    supplied_characters: Iterable[str],
    star_seen: str,
    preserve: str,
    reference_images: str,
    cover: bool,
) -> list[str]:
    """What an edit and a fix both say: whose image is which, the moment, the cast."""
    edit = cast("Mapping[str, str]", _DATA["book"]["edit"])
    assembly = cast("Mapping[str, str]", _BOOK["assembly"])
    subs = _substitutions(settings, prompt_name, picture=True)
    scene = page.formatted(subs).scene
    emotion = page.emotion.format(**subs) if page.emotion else ""
    return [
        _reference_line(
            edit_reference_cast(slots, page, star=story.star, supplied=supplied_characters),
            story,
            star=story.star,
            prompt_name=prompt_name,
            template=reference_images,
        ),
        preserve,
        edit["moment"].format(caption=scene.caption),
        (
            edit["acting"].format(name=prompt_name, action=scene.subject_action)
            if page.star_in_picture
            else edit["acting_cast"].format(action=scene.subject_action)
        ),
        "" if page.star_in_picture else assembly["star_absent"].format(name=prompt_name),
        edit["feeling"].format(emotion=emotion) if emotion else "",
        edit["cast_identity"],
        _slot_block(slots, story, cover=cover),
        _edit_cast_looks(
            slots,
            story,
            subs,
            star_outfit=_star_outfit(story, settings, prompt_name),
            supplied=frozenset(supplied_characters),
        ),
        star_look(settings, prompt_name, star_seen) if page.star_in_picture else "",
        # The visitor's likeness dial, the same bar the reviewer holds the page to.
        _LIKENESS_EMPHASIS[settings.likeness_strength] if page.star_in_picture else "",
        _show_clause(scene),
        edit["no_extras"],
        _avoid_clause(scene),
    ]


def edit_reference_cast(
    slots: Sequence[Slot],
    page: BookPage,
    *,
    star: str,
    supplied: Iterable[str],
) -> list[str]:
    """The cast keys whose portrait follows the plate, in the order sent.

    One function decides this for both the references the edit call carries
    and the prompt line that names them, so image N is always the character
    the prompt says it is. The plate's slots decide who is drawn; a plate
    without slots falls back to the page's cast. The star's portrait always
    exists; anyone else has one when the visitor uploaded a photo or the book
    has the character's fixed portrait (the caller puts both in `supplied`).

    At most `MAX_PLATE_ANCHORS` keys come back: the plate is already one of the
    three references Gemini takes. The star's face is kept first; the rest keep
    their slot order. Callers pass the result to the prompt and to the request
    alike, so image N is still the character the prompt names.
    """
    keys = [slot.cast_key for slot in slots] or (
        [star, *page.cast] if page.star_in_picture else list(page.cast)
    )
    have = {star, *supplied}
    ordered = [key for key in dict.fromkeys(keys) if key in have]
    if len(ordered) <= MAX_PLATE_ANCHORS:
        return ordered
    others = [key for key in ordered if key != star]
    room = MAX_PLATE_ANCHORS - (1 if star in ordered else 0)
    kept = set(others[:room]) | ({star} & set(ordered))
    # The star's face leads when the cap bites; the rest keep their slot order.
    head = [star] if star in kept else []
    return head + [key for key in ordered if key in kept and key != star]


def _reference_line(
    keys: Sequence[str],
    story: StoryEdition,
    *,
    star: str,
    prompt_name: str,
    template: str,
) -> str:
    """Name each reference image after the first, or nothing if there are none.

    `template` is the sentence the entries go into: image 1 is the plate on an
    edit and the page being fixed on a fix.
    """
    if not keys:
        return ""
    edit = cast("Mapping[str, str]", _DATA["book"]["edit"])
    entries = []
    for number, key in enumerate(keys, start=2):
        member = story.cast.get(key)
        label = prompt_name if key == star else (member.label if member else key)
        entries.append(edit["reference_entry"].format(number=number, label=label))
    return template.format(entries="; ".join(entries))


def star_look(settings: CartoonSettings, prompt_name: str, seen: str = "") -> str:
    """The star's look as one prompt line, or "" when there is nothing to say.

    `seen` is the book's one description of the child, read off the approved
    portrait by the reviewer (`describe_star`): the same words the reviewer and
    the decision judge check every page against. The portrait was drawn from
    the visitor's hair picks, so the description already carries them; only
    when no reviewer could look do the picks stand in, on their own.
    """
    said = seen.strip() or " ".join(
        description
        for value, description in (
            (settings.hair_style, _HAIR_STYLE_DESCRIPTIONS[settings.hair_style]),
            (settings.hair_color, _HAIR_COLOUR_DESCRIPTIONS[settings.hair_color]),
        )
        if value not in (HairStyle.AS_UPLOADED, HairColour.AS_UPLOADED)
    )
    if not said:
        return ""
    edit = cast("Mapping[str, str]", _DATA["book"]["edit"])
    return edit["star_look"].format(name=prompt_name, look=said)


def _slot_block(slots: Sequence[Slot], story: StoryEdition, *, cover: bool) -> str:
    """One line per character, in plain measurements the model can follow.

    A rectangle as four floats is not something an image model can place a
    figure with, so each slot is restated as a standing point, a span and a
    height, all as percentages, plus which way the figure turns.
    """
    edit = cast("Mapping[str, str]", _DATA["book"]["edit"])
    facing_wording = {
        "toward": edit["facing_toward"],
        "right": edit["facing_right"],
        "left": edit["facing_left"],
        "away": edit["facing_away"],
    }
    rest_wording = {
        "in_bed": edit["slot_in_bed"],
        "kneeling": edit["slot_kneeling"],
        "seated": edit["slot_seated"],
    }
    described = []
    for slot in slots:
        x, y, w, h = slot.rect
        member = story.cast.get(slot.cast_key)
        label = member.label if member is not None else slot.cast_key
        if slot.rest:
            ground = rest_wording[slot.rest]
        elif cover and y < 0.35:
            ground = edit["slot_floating"]
        else:
            ground = edit["slot_on_ground"]
        # A slot pinned to the top edge is a figure the frame cuts off, not one
        # that fits: telling the model its "head is at 0%" would shrink it.
        line = edit["slot_line_cut"] if y == 0 and not cover else edit["slot_line"]
        described.append(
            line.format(
                label=label,
                bottom=round((y + h) * 100),
                top=round(y * 100),
                left=round(x * 100),
                right=round((x + w) * 100),
                height=round(h * 100),
                facing=f"{facing_wording.get(slot.facing, edit['facing_toward'])} {ground}",
            ).strip()
        )
    return edit["slots"].format(slots="\n".join(described))


def _edit_cast_looks(
    slots: Sequence[Slot],
    story: StoryEdition,
    subs: Mapping[str, str],
    *,
    star_outfit: str,
    supplied: frozenset[str] = frozenset(),
) -> str:
    """The pinned look of everyone on this page, from the bible and nowhere else.

    Deliberately short: a plate edit is about not changing the plate, so each
    character gets its bible line — the same line on every page of the book,
    with the star's name and own pronouns filled in (a girl's bible line must
    not say "his": that pulls the painter away from the portrait) — and the
    anchor image is what carries the face.

    The star's line ends with what they wear (the story's costume, or the
    visitor's outfit pick): a look that says "the costume below" with no
    costume after it is how Red's cover came back in a dress. A supporting
    character whose photo the visitor supplied gets their photo-deferring
    line, the same one the cast sheet uses.
    """
    looks = []
    for slot in slots:
        member = story.cast.get(slot.cast_key)
        if member is None:
            continue
        line = (
            member.look_with_photo
            if member.key in supplied and member.look_with_photo
            else member.look
        )
        look = line.format(**subs) if "{" in line else line
        if member.key == story.star:
            look = f"{look} Clothes: {star_outfit}"
        looks.append(f"- {member.label}: {look}")
    if not looks:
        return ""
    return "THE CHARACTERS (the same on every page):\n" + "\n".join(looks)


def _show_clause(scene: Scene) -> str:
    """The things the page's words name, which the reviewer then looks for."""
    if not scene.must_show:
        return ""
    return _ASSEMBLY["show"].format(items="; ".join(scene.must_show))


def _avoid_clause(scene: Scene) -> str:
    if not scene.must_avoid:
        return ""
    items = ", ".join(scene.must_avoid)
    return _ASSEMBLY["avoid"].format(items=items)


def _join_sections(sections: list[str]) -> str:
    """Join non-empty sections into a prompt, one labelled paragraph each."""
    return "\n\n".join(section.strip() for section in sections if section.strip())
