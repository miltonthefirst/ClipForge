"""A song from a pasted brief (docs/MUSIC-PLAN.md, M6): its lyrics as they are, the rest read."""

from __future__ import annotations

from typing import Any

import pytest
from clipforge.stages.song import LyricsStage, SongError, takes_for
from clipforge.synth.lyrics import SongDraft
from clipforge.synth.song_brief import (
    BriefSpec,
    find_lyrics,
    language_code,
    picture_in,
    voice_caption,
)
from clipforge_contracts import GenerateMusicOptions

from tests.unit.test_song import LYRICS, context_for, draft

pytestmark = pytest.mark.unit

CHAT_ANSWER = """Here's a full song concept for you!

**Title:** Sunday Light

**Style of Music:** Amapiano, log drums, soft piano, female vocals, 112 BPM

**Lyrics:**

**[Intro]**
*(soft piano)*

**[Verse 1]**
Mama's cooking, windows wide
Kids are laughing, side by side
The week was heavy, now it's done
We slow it down beneath the sun

**[Chorus]**
Sunday light, Sunday light
Hold me close, it feels so right

**Verse 2:**
Grandpa's stories, same old jokes
Break the chains of Monday's call

*Chorus x2*

[Outro]
(Sunday light)

**Visuals:** A golden sunset over a township street, warm windows glowing.

Let me know if you'd like a different version or a slower tempo!
"""


def options(**overrides: Any) -> GenerateMusicOptions:
    values: dict[str, Any] = {"lyricsFrom": "BRIEF", "brief": CHAT_ANSWER}
    values.update(overrides)
    return GenerateMusicOptions.model_validate(values)


def spec(**overrides: Any) -> BriefSpec:
    values: dict[str, Any] = {
        "title": "Sunday Light",
        "about": "a slow Sunday with family after a hard week",
        "style": "amapiano, deep log drum, soft piano, soulful",
        "vocal": "female",
        "language": "English",
        "mood": "warm, grateful",
        "bpm": 112,
        "key": "",
        "seconds": 0,
        "scene": "a township street at sunset, warm windows glowing",
        "art_style": "digital painting",
    }
    values.update(overrides)
    return BriefSpec(**values)


class Client:
    """Answers by what is asked for: the brief's form, or a song."""

    model = "qwen3.5:4b"

    def __init__(self, brief: BriefSpec, *songs: SongDraft) -> None:
        self.brief = brief
        self.songs = list(songs)
        self.asked: list[tuple[str, str]] = []

        class Stats:
            def summary(self) -> dict[str, Any]:
                return {"calls": 1}

        self.stats = Stats()

    def is_available(self) -> bool:
        return True

    def generate_structured(self, **kwargs: Any) -> Any:
        model = kwargs["schema_model"]
        self.asked.append((model.__name__, kwargs["prompt"]))
        return self.brief if model is BriefSpec else self.songs.pop(0)


def run(opts: GenerateMusicOptions, client: Client) -> dict[str, Any]:
    stage = LyricsStage(trends=None, client_factory=lambda _c: client)  # type: ignore[arg-type, return-value]
    checkpoint = stage.run(context_for(opts)).checkpoint
    assert checkpoint is not None
    return checkpoint


# ── The lyrics, by rule ──────────────────────────────────────────────────────


def test_a_chat_answers_lyrics_are_found_word_for_word() -> None:
    lyrics = find_lyrics(CHAT_ANSWER)
    assert lyrics is not None
    assert lyrics.startswith("[Intro]\n\n[Verse 1]\nMama's cooking, windows wide")
    # A sung line that begins like a section name stays sung.
    assert "Break the chains of Monday's call" in lyrics
    assert "[Break" not in lyrics
    # "Chorus x2" sings the chorus again; the direction and the chat around it go.
    assert lyrics.count("Hold me close, it feels so right") == 2
    assert "soft piano" not in lyrics
    assert "Visuals" not in lyrics and "Let me know" not in lyrics and "Title" not in lyrics


def test_plain_headings_and_a_repeat_line_become_sections() -> None:
    text = (
        "Verse 1\nI wake up early, coffee black\nNo looking back\n\n"
        "Chorus:\nWe rise, we rise\nUp into the skies\n\n"
        "Verse 2 - softer\nDrop it low and let it go\nSteady flow\n\n"
        "Repeat Chorus\n\nStyle: drill, dark 808s"
    )
    assert find_lyrics(text) == (
        "[Verse 1]\nI wake up early, coffee black\nNo looking back\n\n"
        "[Chorus]\nWe rise, we rise\nUp into the skies\n\n"
        "[Verse 2 - softer]\nDrop it low and let it go\nSteady flow\n\n"
        "[Chorus]\nWe rise, we rise\nUp into the skies"
    )


def test_lyrics_under_a_heading_with_no_markers_get_them() -> None:
    text = "Lyrics:\nfirst line here\nsecond line here\n\nhook line\nhook again\n\nthird line\nfourth\n\nhook line\nhook again"
    lyrics = find_lyrics(text)
    assert lyrics is not None
    assert lyrics.startswith("[Verse 1]\nfirst line here")
    assert lyrics.count("[Chorus]") == 2 and "[Verse 2]\nthird line" in lyrics


# A chat answer as one copy left it: its markdown escaped, each marker on the
# line of its first words, and each stanza's lines run together.
COPIED_ANSWER = r"""Title: The Love of My Life

Style: Romantic Afro-soul, warm piano, soft percussion.

Lyrics:

\[Intro\] Oh, my love If I had a thousand lifetimes I'd find you every time

\[Verse 1\] Before you, I was walking alone Building dreams without a home Then you came and changed my skies Put forever in my eyes

No shortcuts, no easy road I carry dreams, I carry the load Every failure, every scar Reminds me who I really are

\[Chorus\] I am unbreakable! I am unstoppable! No matter how hard the world may fall I will rise above it all!

\[Drop\] Rise! Rise! Never back down! Fight! Fight! Take the crown!

\[Outro\] In every lifetime Through every season You're still my reason

If you want, I can also write a version for Suno with Afrobeats and Amapiano influences and a longer bridge.
"""


def test_a_copied_answer_with_escapes_and_run_together_lines_is_found() -> None:
    assert find_lyrics(COPIED_ANSWER) == (
        "[Intro]\nOh, my love\nIf I had a thousand lifetimes\nI'd find you every time\n\n"
        "[Verse 1]\nBefore you, I was walking alone\nBuilding dreams without a home\n"
        "Then you came and changed my skies\nPut forever in my eyes\n\n"
        "No shortcuts, no easy road\nI carry dreams, I carry the load\n"
        "Every failure, every scar\nReminds me who I really are\n\n"
        "[Chorus]\nI am unbreakable!\nI am unstoppable!\n"
        "No matter how hard the world may fall\nI will rise above it all!\n\n"
        # Shouts too short to be lines are kept with the line they lead into.
        "[Drop]\nRise! Rise! Never back down!\nFight! Fight! Take the crown!\n\n"
        "[Outro]\nIn every lifetime\nThrough every season\nYou're still my reason"
    )


def test_lyrics_with_their_line_breaks_are_not_cut_at_names() -> None:
    text = (
        "[Verse 1]\nWe danced all night in the streets of Lagos until the dawn came\n"
        "Holding on to Mama and the songs she sang\n\n"
        "[Chorus]\nOh Lagos, Lagos\nYou keep me alive"
    )
    lyrics = find_lyrics(text)
    assert lyrics is not None
    assert "We danced all night in the streets of Lagos until the dawn came" in lyrics
    assert "Holding on to Mama and the songs she sang" in lyrics


def test_a_copied_brief_is_sung_as_written_and_its_words_are_not_read_twice() -> None:
    client = Client(spec())
    checkpoint = run(options(brief=COPIED_ANSWER), client)
    assert [name for name, _ in client.asked] == ["BriefSpec"]  # nothing written
    assert checkpoint["lyricsGiven"] and checkpoint["lyrics"] == find_lyrics(COPIED_ANSWER)
    read = client.asked[0][1].split("It comes with lyrics")[0]
    assert "Romantic Afro-soul" in read
    assert "walking alone" not in read and "unbreakable" not in read


def test_a_brief_without_lyrics_has_none() -> None:
    assert (
        find_lyrics("An upbeat afrobeats song about Lagos traffic, male voice, 3 minutes") is None
    )
    assert find_lyrics("[Verse 1]\nonly one line") is None


@pytest.mark.parametrize(
    ("given", "code"),
    [
        ("English", "en"),
        ("sw", "sw"),
        ("Swahili and English", "sw"),
        ("isiZulu", "unknown"),
        ("", "en"),
    ],
)
def test_the_language_is_one_the_music_model_knows_or_unknown(given: str, code: str) -> None:
    assert language_code(given) == code


def test_a_duet_and_a_choir_are_said_and_any_lets_takes_differ() -> None:
    assert voice_caption("duet") == "male and female duet vocals"
    assert voice_caption("any") is None


# ── The job ──────────────────────────────────────────────────────────────────


def test_a_brief_with_lyrics_is_sung_as_written_and_sounds_as_it_asks() -> None:
    client = Client(spec(language="sw"))
    checkpoint = run(options(), client)
    assert [name for name, _ in client.asked] == ["BriefSpec"]  # nothing written
    assert checkpoint["lyrics"] == find_lyrics(CHAT_ANSWER) and checkpoint["lyricsGiven"]
    assert checkpoint["title"] == "Sunday Light" and checkpoint["series"] == "Amapiano"
    assert checkpoint["scene"].startswith("a township street")
    # The sung lines are not read twice: the model sees the rest of the brief.
    assert "Mama's cooking" not in client.asked[0][1].split("It comes with lyrics")[0]

    takes = takes_for(context_for(options()), options(takes=2), checkpoint)
    assert all(t["caption"].startswith("amapiano, deep log drum") for t in takes)
    parts = [t["caption"].split(", ") for t in takes]
    assert all("female vocal" in p and "male vocal" not in p for p in parts)
    assert all(t["vocalLanguage"] == "sw" and t["bpm"] == 112 for t in takes)


def test_given_lyrics_are_sung_in_full_and_a_longer_ask_is_filled() -> None:
    short = run(options(), Client(spec()))
    assert short["seconds"] < 180
    longer = run(options(), Client(spec(seconds=200)))
    assert longer["seconds"] == 200


def test_a_brief_without_lyrics_is_written_from_the_brief() -> None:
    brief = "An upbeat afrobeats song about chasing dreams in Lagos traffic, male voice, 3 minutes"
    client = Client(spec(title="Traffic Dreams", vocal="male", seconds=180, bpm=0), draft())
    checkpoint = run(options(brief=brief), client)
    assert [name for name, _ in client.asked] == ["BriefSpec", "SongDraft"]
    written = client.asked[1][1]
    assert "Write a song from this brief" in written and "Lagos traffic" in written
    assert "The music: amapiano, deep log drum" in written and "3 min 0 s" in written
    # The brief named no title, so the one written with the words is kept.
    assert checkpoint["title"] == "Sunday Light" and checkpoint["lyrics"] == LYRICS
    assert checkpoint["bpm"] == 112 and checkpoint["language"] == "en"
    assert checkpoint["voice"] == "male vocal" and not checkpoint["lyricsGiven"]


def test_a_brief_for_an_instrumental_writes_nothing() -> None:
    client = Client(spec(vocal="instrumental", seconds=90))
    checkpoint = run(options(brief="a calm lo-fi beat to study to, no vocals, 90 seconds"), client)
    assert checkpoint["lyrics"] is None and checkpoint["seconds"] == 90
    takes = takes_for(context_for(options()), options(takes=1), checkpoint)
    assert takes[0]["instrumental"] and takes[0]["caption"].endswith("instrumental")


def test_a_style_chosen_on_the_form_wins_over_the_brief() -> None:
    checkpoint = run(options(style="gospel, choir, organ"), Client(spec()))
    assert checkpoint["style"] == "gospel, choir, organ" and checkpoint["series"] == "Gospel"


def test_an_empty_brief_is_refused() -> None:
    with pytest.raises(SongError, match="needs the brief"):
        run(options(brief="   "), Client(spec()))


# ── The brief's own picture ──────────────────────────────────────────────────

STILL_LOADING = """Title: Still Loading (We Go Again)

Style: Soulful Afro-fusion, warm acoustic guitar.

Video picture: A quiet African countryside at sunset. An old wooden desk beside an open window holds a laptop and a half-finished cup of coffee. No people, logos or writing.


Lyrics:

\\[Verse 1\\] Another year is closing"""


def test_the_briefs_picture_is_taken_word_for_word() -> None:
    assert picture_in(STILL_LOADING) == (
        "A quiet African countryside at sunset. An old wooden desk beside an open window "
        "holds a laptop and a half-finished cup of coffee. No people, logos or writing."
    )


def test_a_picture_over_several_lines_stops_at_the_next_part() -> None:
    brief = (
        "**Cover art:** A lighthouse on a cliff at dawn,\n"
        "gulls over a grey sea.\n"
        "**Tempo:** 90 BPM\n"
        "[Verse 1]\nHold the light"
    )
    assert picture_in(brief) == "A lighthouse on a cliff at dawn, gulls over a grey sea."


def test_a_brief_with_no_picture_has_none() -> None:
    assert picture_in(CHAT_ANSWER.replace("**Visuals:**", "")) is None
    assert picture_in("Style: video game music, chiptune") is None


def test_lyrics_right_under_the_picture_are_not_part_of_it() -> None:
    brief = (
        "Video picture: A quiet countryside at sunset. An old desk holds a laptop.\n"
        "\\[Verse 1\\] Another year is closing Another door I knock on\n"
        "\\[Chorus\\] We go again"
    )
    assert picture_in(brief) == "A quiet countryside at sunset. An old desk holds a laptop."
    for after in (
        "Lyrics (Swahili & English):",
        "Let me know if you want a darker version!",
        "---",
        "**Camera:** slow drone push-in",
        "Theme: starting over",
    ):
        assert picture_in(f"Video picture: A lighthouse on a cliff at dawn.\n{after}") == (
            "A lighthouse on a cliff at dawn."
        )


def test_the_picture_label_that_means_the_video_wins_wherever_it_is() -> None:
    brief = (
        "**Background:** Written after a long year of job hunting and starting over.\n"
        "**Thumbnail:** Bold yellow text STILL LOADING over a dark loading bar\n"
        "**Video picture:** A quiet countryside at sunset, a desk by an open window."
    )
    assert picture_in(brief) == "A quiet countryside at sunset, a desk by an open window."
    assert picture_in("**Background:** Written after a long year of job hunting.") is None
    assert picture_in("Thumbnail: Bold yellow text over a dark loading bar") is None


def test_the_apps_own_prompt_is_not_taken_for_the_picture() -> None:
    from pathlib import Path

    source = Path(__file__).parents[4] / "apps/web/src/app/features/music/song-form.ts"
    template = source.read_text(encoding="utf-8").split("ASSISTANT_PROMPT = `")[1].split("`")[0]
    assert picture_in(template + "a song about starting over") is None
    answer = "Title: Again\n\nVideo picture: A rooftop at dusk over a quiet city.\n"
    assert picture_in(template + "starting over\n\n" + answer) == (
        "A rooftop at dusk over a quiet city."
    )


def test_a_note_among_the_lyrics_does_not_beat_the_briefs_picture() -> None:
    brief = (
        "**Visuals:** A golden sunset over a township street.\n\n"
        "[Verse 1]\n*Visual: steam rising from pots on a stove*\nMama's cooking, windows wide\n"
        "Visual: rain on a window at night\nAnother year is closing"
    )
    assert picture_in(brief) == "A golden sunset over a township street."
    alone = "[Verse 1]\nVisual: rain on a window at night\nAnother year is closing"
    assert picture_in(alone) == "rain on a window at night"


def test_a_picture_set_out_as_a_heading_list_or_parts_is_read_whole() -> None:
    assert picture_in("## \U0001f3ac Video picture\n\nA harbour at dawn, fishing boats.\n") == (
        "A harbour at dawn, fishing boats."
    )
    assert picture_in("7. Video picture: A harbour at dawn, fishing boats.") == (
        "A harbour at dawn, fishing boats."
    )
    parts = (
        "Video picture:\nForeground: a wooden table with a notebook.\n"
        "Background: hills under the first stars.\nTempo: 98 BPM"
    )
    assert picture_in(parts) == (
        "Foreground: a wooden table with a notebook. Background: hills under the first stars."
    )


def test_a_note_in_the_lyrics_loses_to_a_picture_after_them() -> None:
    brief = (
        "[Verse 1]\n\U0001f3ac Visual: close-up of a kettle on a stove\n"
        "Mama's cooking, windows wide\n\n"
        "**Visuals:** A golden sunset over a township street,\nwarm windows glowing.\n"
    )
    assert picture_in(brief) == "A golden sunset over a township street, warm windows glowing."


def test_a_picture_in_parts_is_read_whole_or_left_to_the_model() -> None:
    listed = (
        "**Video picture:**\n"
        "- **Setting:** a quiet countryside at sunset, a long dusty road\n"
        "- **Lighting:** golden light through an open window\n"
        "- **Mood:** nostalgic and hopeful\n"
        "- **Objects:** an old wooden desk, a laptop, a calendar\n\n"
        "Lyrics:\n[Verse 1]\nAnother year"
    )
    assert picture_in(listed) == (
        "Setting: a quiet countryside at sunset, a long dusty road "
        "Lighting: golden light through an open window Mood: nostalgic and hopeful "
        "Objects: an old wooden desk, a laptop, a calendar"
    )
    spaced = "Video picture:\n\nSetting: a harbour at dawn.\n\nObjects: fishing boats, nets.\n"
    assert picture_in(spaced) == "Setting: a harbour at dawn. Objects: fishing boats, nets."
    unknown = (
        "**Video picture:**\n- **Setting:** a harbour at dawn\n- **Camera:** slow drone push-in\n"
    )
    assert picture_in(unknown) is None


def test_backing_vocals_and_a_back_story_are_not_the_picture() -> None:
    for after in (
        "Background vocals: soft female harmonies on every chorus",
        "Background: A song about resilience after a long year.",
        "Mood: nostalgic",
    ):
        brief = f"Video picture: A quiet countryside at sunset, an old desk.\n{after}"
        assert picture_in(brief) == "A quiet countryside at sunset, an old desk.", after
