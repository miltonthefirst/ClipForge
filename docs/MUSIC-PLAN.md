# Generated music: our own tracks, made on this PC

> ClipForge writes its own music on the local GPU: beds under clips and composed
> videos first, then tracks published to the connected YouTube channel as videos
> of their own. Every track is ours to use, so nothing on the channel is claimed
> by someone else's Content ID.

**Status:** planned 2026-11-15, from the owner's ask: "a feature for generating
music for our youtube channel that's already connected". The owner's answers the
same day: standalone tracks are wanted ("all that can make more views possible"),
and the M1 spike is approved. **M1 ran 2026-11-15: it fits, and it is fast** (§3,
M1 results). The first slice of M2 is built and live: the library
(`tracks/{id}`, `clipforge-worker import-tracks`) and a **Music page** that plays
each track from the PC (over the home wifi on a phone, through the loopback file
server in the desktop app) and records Keep or Discard. The twelve M1 tracks are
in it, waiting on the owner's verdict. Generating from the app (the job, the
broker class, the package proper) is the rest of M2.

**2026-11-17: "Make a track" is built (M2 and M5 together).** A
`GENERATE_MUSIC` job, from a form on the Music page: the words come from an
idea, a trend, the owner's notes, or none (an instrumental). LYRICS has the
local model write a title and lyrics (`clipforge/synth/lyrics.py`), SING runs
`packages/ngoma/generate.py` in its own process and imports each take as a NEW
track with its lyrics and where it came from. Vocals on the 6 GB tier were
spiked the same day (§3, M5 results).

## 1. Why

- **Today a track comes from YouTube.** The `MUSIC` job downloads a track with
  yt-dlp (`media/music.py`, `media/sources.py`). Scoring a clip with someone
  else's song is how a channel collects Content ID claims, and it is the one
  input to a published clip that ClipForge cannot vouch for.
- **The plan already allowed for this.** PLAN.md (synthesis track, "Generated
  music") marked generated music as licence-gated: MusicGen is out because its
  output is CC BY-NC, and Apache or MIT generators are in (D14). Its stated
  zero-risk default was a curated library, and a generator *is* that library,
  filled on demand.

## 2. Decisions (taken 2026-11-15, open to revision)

| Question | Decision | Why |
|---|---|---|
| What the ask means | **Both uses, in this order.** (1) Beds under clips and composed videos. (2) Tracks published as their own videos, full length and as Shorts. | The owner wants whatever brings more views (2026-11-15). (1) comes first because it reuses the existing `MUSIC` job. (2) is approved, inside the guardrails in §5. |
| Model | **ACE-Step 1.5**, the standard model (not XL). | MIT code and weights; the model card permits commercial use of what it makes. The standard model runs in under 4 GB of VRAM with offloading, inside the 5.4 GB budget (PLAN.md §2.1). The 4B XL needs at least 12 GB, so it is out. The licence is re-read for the exact checkpoint at install time and recorded on every track. |
| Where it runs | **Its own package and its own venv** (torch), started as a subprocess per batch. | ADR-0002 keeps torch out of the worker. A process that exits at the end of each batch also releases the GPU for certain, which is what the ModelBroker verifies through NVML. Sarungano's `izwi` package runs the same way. |
| GPU | A **fourth broker model class**, exclusive, on the GPU lane. | It cannot share the card with Whisper or the LLM. |
| Package | `packages/ngoma` ("drum" in Shona), **a working name**. No imports from `clipforge`. | It is built to be lifted out, like Sarungano's `izwi` and `ona`, and named in the same style. Sarungano's chapter videos have no music today and would be the second user. |
| Vocals | **Instrumental by default.** Lyrics are an explicit option. | Lyrics double the ways a track can go wrong, and most beds want none. |
| Imitation | **Prompts naming an artist, band or song are refused.** | The same line as "no likeness of real people" for the drawn videos. A style is described ("warm lo-fi, 80 bpm, Rhodes"), never attributed. |
| Disclosure | The uploader gains **`containsSyntheticMedia`**, set to true for any video carrying a generated track. | The field exists on `videos.insert` and `videos.update` (`status.containsSyntheticMedia`) and ClipForge never sets it today. YouTube lists AI-generated music among the content to disclose, and disclosure does not by itself limit monetisation. |
| Auto-publish | **No** (D15 stands). | A person approves every upload, a standalone track included. |

## 3. What gets built

### Phase M1: spike (half a day)

- Install ACE-Step 1.5 in `packages/ngoma/.venv`.
- On the RTX 3050, measure peak VRAM (NVML), wall time and RAM for 30 s, 60 s
  and 180 s instrumentals, cold and warm.
- Listen to five prompts that fit the channel.
- Record the numbers in this document and decide the length cap from them.
- **Stop here if** peak VRAM leaves no room under 5.4 GB with the desktop open,
  or if quality is not usable. Fallback: a curated CC0 or royalty-free library
  behind the same Track contract.

#### M1 results (2026-11-15)

ACE-Step 1.5 at commit `ca1e85f`, the 2B turbo DiT only (no LM), INT8
weight-only with `torch.compile`, full CPU offload, 8 steps, instrumental, one
seed. RTX 3050 6 GB, torch 2.7.1+cu128, Windows 11. Card baseline 624 MiB
(desktop plus an idle ComfyUI). Raw numbers: `packages/ngoma/out/measurements.jsonl`.

| Length | Generate (warm) | Faster than real time | torch peak | Card peak | RAM peak, fresh process |
|---|---|---|---|---|---|
| 30 s | 7.4 to 10.7 s | 2.8x to 4.1x | 4.6 to 4.8 GB | 5.4 to 5.6 GB | 11.4 GB |
| 60 s | 11.8 to 12.2 s | about 5x | 4.9 GB | 5.7 GB | not measured alone |
| 180 s | 24.2 to 26.4 s | about 7x | 4.9 GB | 5.7 GB | 11.5 GB |

Model load: 2 to 4 s. All five prompts at 30 s and 60 s, and two at 180 s, made audio.

What this settles:

- **It fits, with little to spare.** The card peaks around 5.7 of 6.1 GB, the
  §2.1 budget almost exactly. It must run alone on the GPU lane: ComfyUI or
  Ollama holding the card at the same time would not fit, so the broker's
  exclusivity is required, not optional.
- **INT8 with `torch.compile` works on Windows.** The plain-offload fallback
  was not needed.
- **One process per batch, then exit.** Eleven tracks in one process grew
  peak RAM from 11 GB to 23 GB, and the twelfth (180 s) died with a
  segmentation fault while offloading. The same 180 s track in a fresh process
  peaked at 11.5 GB and finished in 26 s. This was already the plan for
  releasing the GPU; it is now also the fix for memory. A batch is capped at a
  few tracks.
- **Length is not the constraint.** A 3-minute track takes under half a
  minute, so full-length uploads (M4) are cheap.
- **ACE-Step's start-up check wants the 1.7B LM**, and downloads the whole
  10 GB repository when it is missing. The spike replaces that one check with
  the three parts it loads and sets `HF_HUB_OFFLINE=1`; `ngoma` must do the
  same.

Still open: **quality, by ear.** The tracks are in `packages/ngoma/out/`
(`int8-30s/`, `int8-60s/`, `int8-180s/`, one per prompt; `measurements.jsonl`
maps each file to its prompt). M2 starts once the owner says they are usable.

### Phase M2: the generator and the library

- **`packages/ngoma`:** `generate(prompt, seconds, bpm?, key?, seed, lyrics?)` →
  WAV plus a sidecar JSON holding the model, checkpoint hash, licence, prompt,
  seed and timings. A CLI entry, and the package's own tests (no GPU in unit
  tests).
- **Contracts:**
  - a `Track` (id, title, prompt, seconds, bpm, key, instrumental, seed, model,
    licence, status, the file's path on the worker, an optional bucket copy);
  - a `GENERATE_MUSIC` job type, a new job type rather than new stages
    (as D10 did for `COMPOSE`).
- **Worker:**
  - the stage takes the broker lease, runs the package and verifies the release;
  - beats are analysed with the existing `media/beats.py`, so a generated track
    lands on the beat like a downloaded one;
  - loudness is normalised to the clip target (-14 LUFS).
- **Rules:** clients may create a `GENERATE_MUSIC` job and keep, rename or
  discard a track. Nothing else.
- **PWA, a Music page:**
  - generate (mood, tempo, length, instrumental or lyrics, a free prompt with
    the artist rule enforced on both sides);
  - listen (through the home route at home, otherwise the bucket copy);
  - keep or discard; regenerate with the same seed or a new one.

### Phase M3: scoring clips with our own tracks

- `MusicOptions` gains `trackId` as the alternative to a URL. The clip's music
  picker lists kept tracks first.
- The track's provenance goes onto the clip's `synthesis` record (already
  planned in PLAN.md Phase 15).
- When the track is ours, publishing sets `containsSyntheticMedia: true`.

### Phase M4: tracks as videos (approved 2026-11-15)

- A `COMPOSE`-style job turns a kept track into two videos:
  - **full length** (16:9), a drawn loop or a waveform visual from the
    deterministic Pillow renderer in `media/cartoon.py`;
  - **a Shorts cut** (9:16, under 60 s), from the track's strongest section.
    The beat analysis already finds where the pulse lands. Shorts are where a
    new channel's views come from, and ClipForge already renders vertical.
- Both carry the title and a prompt-derived description, and go through the
  same review and `PUBLISH` path, with no new upload code.
- Tracks are grouped into **series** (a mood or theme, a playlist each), so the
  channel reads as curated rather than mass-produced (§5).

**Built 2026-11-17 (0.0.9), M4a.** A `MUSIC_VIDEO` job with one CPU stage,
`VISUALIZE` (`stages/music_video.py`, `media/visualizer.py`). ffmpeg draws the
picture rather than Pillow: an animated radial gradient in the series' colours,
the track's own waveform with a soft glow, and the title, about a minute for a
three-minute track. It makes a 1920x1080 full video and a 1080x1920 Short of the
loudest 55 seconds (RMS), faded and normalised to -14 LUFS. Each becomes a clip
carrying `trackId`, PENDING review; publishing declares `containsSyntheticMedia`
for any clip with a `trackId`. The rules let a client start one only for a
KEPT track. The Music page has a "Make videos" button on each kept track.

**Built 2026-12-06, following a song to its publication.** Make video opens a
chooser: the full video, the Short, or both (what the track lacks is ticked;
the Short remembers the last choice). Each track shows its videos, newest
version of each, from "in review" through approved and queued to published,
with a Watch link and a link to the clip's Review or Publish page; a header
chip says how far the furthest one got, and a filter narrows the list to
tracks with no video yet (a rejected video does not count as one). Nothing is
stored on the track for this: the page reads the music video clips by their
`track-{id}` candidate prefix (which remakes inherit), MUSIC_VIDEO jobs still
running or failed, publish jobs, and each approved clip's publications
(`features/music/track-videos.ts`). A clip's Review and Publish pages link back
to `/music?track=…`. Remakes now keep `trackId`, which they used to drop,
losing the synthetic-media declaration with it.

**Still to do, M4b: playlists per series.** The channel was authorised with
`youtube.upload` and `youtube.readonly`; creating playlists and adding to them
needs the `youtube` scope, so the channel has to be authorised once more on the
YouTube page first. Tracks already carry `series` for it.

### Phase M5: lyrics, from a trend or from notes (asked 2026-11-17)

The owner's asks: songs with lyrics written from what is trending, "so that it
becomes interesting", and, later, songs made from lecture notes.

- **One writer, two sources.** The local model (`qwen3.5:4b`, already brokered)
  writes lyrics in ACE-Step's tagged form (`[verse]`, `[chorus]`, `[bridge]`)
  from either a trend (its topic and angle, from `trends/{id}`) or text the
  owner pastes (lecture notes). Then a style prompt, as now, and the track is
  generated with vocals.
- **Lecture notes:** a study song. The writer is told to keep the facts
  right and make the chorus the thing to remember; the notes stay on the PC.
- **Guardrails, from the trend side:** no real person's name or likeness in a
  lyric (the drawn-video rule), nothing defamatory, no quoting another song's
  words. A trend about a person is written about the event, not the person.
- **The open risk: vocals on the 6 GB tier.** M1 measured instrumentals only,
  with no LM. ACE-Step's DiT does take lyrics without the LM, but vocal quality
  at INT8 on this card is unmeasured. A spike first (a few lyric songs, judged
  by ear on the Music page, as M1 was); if vocals are poor, the fallback is the
  0.6B LM in the 6-8 GB tier settings, measured for memory.
- **Where it lands:** the same library and the same Keep/Discard, then the same
  Make videos. A lyric video can show the words in time later; the first
  version uses the M4 look.

#### M5 results (2026-11-17)

Four lyric songs, 150 s each, written by hand to ACE-Step's lyric guide
(`vendor/ACE-Step-1.5/docs/en/Tutorial.md`, "About Lyrics"): an amapiano song
("Sunday Light") and a photosynthesis study song ("Turning Light Into Life"),
two takes each with different seeds and voices, no LM, INT8, 8 steps. In the
library for the owner to judge by ear.

- **Speed on an idle card: 16 s for 60 s of vocals**, in line with M1.
- **Sharing the card is ruinous.** The first run started while Sarungano's
  ComfyUI held 2.4 GB for a Flux job: 4.9 GB of torch did not fit, spilled
  into shared memory, and each song took 8 to 13 minutes instead of about 30
  s. So SING waits for ComfyUI's queue to empty, asks it to unload
  (`POST /free`, the call Sarungano makes itself before training), and only
  then takes the broker's lease for `ngoma_vram_mb` (5000). A run past
  `ngoma_timeout_s` (30 min) is killed and retried later.
- **Trends are mostly politics and named people.** The writer is told to
  write the feeling under a headline, never the headline; every capitalised
  word in the trend is checked for in the result, a song that keeps one is
  asked for again once and then refused.

#### Notes as files, and waiting for the card (2026-11-18)

The owner's asks, after the first songs: "I normally get them in pdf, word or
PowerPoint... the word count should not be limited", and, after a song failed
on a busy card, "it should wait for it to be free instead of failing".

- **Files.** The form uploads the notes to `notes/{uid}/{id}/{name}` (PDF,
  .docx, .pptx, .txt, .md, at most 100 MB; storage.rules). Typed notes over
  8,000 characters go up the same way as a text file. LYRICS fetches the file,
  reads the words out of it (`clipforge/synth/notes.py`: pypdf, python-docx
  with tables, python-pptx with speaker notes), and deletes the bucket copy
  once the song is written; a lifecycle rule collects any left after two days.
  Scanned PDFs have no text and say so; old .doc and .ppt say to save as the
  new format.
- **No length limit.** Notes over 9,000 characters are read in pieces of
  9,000; each gives its key facts, and those are cut down to what the song's
  length can teach (6, 10 or 14 points), in rounds if there are many. An
  optional *focus* keeps only one part. Measured: 22,500 words in 17 pieces,
  4.5 minutes, before the song is written.
- **Waiting, not failing.** The failed song asked for 5000 MiB with 4924 in
  budget on a card holding only the desktop: the ask was wrong (now 4600, i.e.
  5300 free, from the 5.2 GB measured). And a busy card is now waited for: the
  stages ask again every 30 s, free an idle ComfyUI each time, show
  "Waiting for the card: X MiB free, Y needed", and give up only after
  `song_gpu_wait_s` (6 hours).

#### Background pictures, and length from the words (2026-11-18)

The owner's asks: "a very nice background image in relation to the context of
the music", and "the duration should be determined by the lyrics... and a max
length as well because sometimes I might need long videos songs".

- **ARTWORK** (GPU lane) ends a GENERATE_MUSIC job and starts a MUSIC_VIDEO
  one when the track has no picture. LYRICS now also returns a *scene* (one
  place, its light, weather, colours and objects; never a person or writing,
  the drawn-videos rule) and an art style; an older track or an instrumental
  has a scene written from its title, sound and words. FLUX.2 klein 4B
  (Apache 2.0) in Sarungano's ComfyUI paints it at 1536x864 and 864x1536
  (measured: 22 s and 17 s), using ona's txt2img graph, copied in
  `clipforge/media/comfy.py`. The model has no negative prompt and naming a
  thing to avoid can draw it, so the scene says only what is there. ComfyUI
  is asked to unload afterwards unless Sarungano has work queued. No ComfyUI:
  no picture, and the video is drawn on the gradient as before (since
  2026-12-10 ARTWORK first starts ComfyUI if it is down; see M6).
- **Two lessons from the first real song.** Told "only places and things", the
  model still wrote "children running, adults watching"; so every sentence
  with a person in it is dropped before painting (`people_free`). And
  "album cover art" or "fine art painting" in the prompt drew a logo and a
  signature in a corner; the prompt now asks for the place filling the frame,
  and the video trims 4% off each edge of the picture.
- **The video** drifts the picture slowly (a crop with a moving origin,
  about 3x real time at 1080p), with the wave a quieter, half-height band low
  in the frame and the song's title as the big text. A song's YouTube
  description now carries its lyrics (up to the clip's 2,000 characters).
  **Since 2026-12-12 no credits:** the owner dropped the "Made on our own PC
  with ACE-Step 1.5 ... (MIT)" line, the FLUX.2 klein picture credit and the
  model name in the drawn footer ("ClipForge Music · AI-generated"): nothing
  says how or where a video was made. Disclosure is unchanged (§5).
- **Length.** `maxSeconds` (1 to 10 minutes since 2026-11-21, default 4) replaces the fixed
  length. The writer aims for it (longer targets get `extended` and `epic`
  shapes with a third and fourth verse and instrumental breaks), and the song
  is made as long as its words take: two bars a sung line, four for an intro
  or outro, eight for a section with no words, at the song's tempo, rounded up
  to 5 s. An instrumental is `maxSeconds` long. **Eight minutes measured:** 67 s
  to make, card peak 5,975 of 6,144 MiB. **Ten minutes measured
  2026-11-21**, when the owner asked for no 8-minute limit: 136 s to make, peak
  5,921 MiB, so the cap is now the model's own 10 (`DURATION_MAX = 600`).

The writer's prompt (`lyrics-v1`): section tags, six to ten syllables a line,
one image per song, a repeated hook, abbreviations spelled out (A T P), no
real people, brands, songs or sides in politics; a notes song uses only facts
from the notes, accuracy over rhyme.

### Phase M6: a song from a pasted brief (asked 2026-11-21)

The owner's ask: "there are many options for me to choose from of which I'm
not much of a music person … add an option to type input from either chatgpt
or anywhere that I can specify everything without choosing on the available
option, then the system will decode that message and create the video."

**Built 2026-11-21.** A fifth source, `lyricsFrom: BRIEF`, first and selected
by default in "Make a track". The form shows one large box and **Copy a prompt
for ChatGPT**, which copies a request asking an assistant for a title, style,
vocals, language, tempo, length, a video picture and bracketed lyrics; the
owner adds their idea after its last line and pastes the answer back. The
style, voice and length pickers are hidden; only Takes remains. The job
carries `brief` (up to 10,000 characters) and no `style`. The rules let only
BRIEF leave `style` out, and a style sent with a brief wins.

LYRICS decodes it in two parts (`clipforge/synth/song_brief.py`):

- **The lyrics are found by rule, never by the model**, because a 4B model
  asked to copy lyrics rewrites them. They run from the first section marker
  (or a "Lyrics" heading) to a `Style:`-like label or a closing paragraph of
  chat. `**Verse 1:**`, `(Chorus)` and `## Bridge` become `[Verse 1]` and the
  rest; "Chorus x2" or "Repeat chorus" sings the first chorus again; lines like
  `(guitar solo)` are dropped. A plain line counts as a marker only when it is
  just the name, so "Break the chains" stays sung. Lyrics with no markers under
  a "Lyrics" heading get them: a stanza that repeats is the chorus.
- **The rest is read by the local model** into a `BriefSpec`: the sound in
  words (an artist's name becomes what they sound like), the voice (female,
  male, duet, choir, instrumental, any), the language, the tempo, the key, a
  length, a title and the background scene. The scene still goes through
  ARTWORK's people filter.

With no lyrics, the usual writer writes them from the brief (`BRIEF_TASK`),
aimed at the length asked for. A brief's own lyrics are sung in full, as long
as they need, or longer if the brief asks; they are sung in their own language
if ACE-Step knows it, otherwise as `unknown` so it listens for itself. SING
uses the brief's style, voice and language over the form's.

Calls made without asking, open to change:

- **The owner's lyrics are not checked for names.** Trend songs are checked
  because their source is news about named people. A pasted song is the
  owner's own, and every take still arrives as NEW for review. If a pasted
  song names someone, nothing stops it.
- **Lyrics the PC writes from a brief are English**, as every song so far has
  been; a brief asking for Swahili without giving lyrics gets English words.
- **BRIEF is the default source**, because the owner asked for the form that
  needs no choices.

#### The brief's own picture (2026-12-10)

The owner: the brief songs "didn't follow script for making the cover pic".
Two causes. ComfyUI did not come back after the PC restarted on 2026-12-09
(nothing starts it but Sarungano, when Sarungano needs it), so four songs and
their videos were drawn on the gradient without a word on the job. And where
a picture was painted, it was the model's re-telling of the brief's "Video
picture": "an old wooden desk beside an open window, a laptop, a calendar"
became a dusty road under the first stars.

- **ARTWORK starts ComfyUI** when it is not answering, from `comfyui_dir`
  (`CLIPFORGE_COMFYUI_DIR`), detached as Sarungano starts it, inside the card
  lease, logging to `~/.clipforge/comfyui.log`.
- **The brief's own words are painted** (`picture_in`, `brief_scene`) when
  they are safe to paint as written: what they say to leave out ("no people,
  logos or writing") is taken out, and anyone in them, a likeness or a name the
  model left out, or anything written in them leaves the painting to the
  model's people-free reading. LYRICS still stores only that reading. The
  label that most surely means the video's background wins, and a note
  among the lyrics loses to a picture outside them.
- **A MUSIC_VIDEO job that paints a missing picture** reads the scene and the
  brief from the job that made the track, instead of guessing a new one.
- **A series is the style's lead genre**, at most 40 characters and never cut
  inside a word: "Zimbabwean Afro-dancehall meets melodic hip-hop; deep log
  drum" had made "... hip-hop; deep log dr" a video's title and tag.
- The four songs were painted again and their videos made again.

Calls made without asking, open to change:

- **A picture that cannot be painted still gives a video on the gradient**,
  as decided on 2026-11-18; a card busy for `song_gpu_wait_s` now does the
  same instead of failing the job.
- **A name that opens a sentence** ("Beyonce on a white horse") is not caught;
  a name inside one, and "a mural/statue of ...", are.

### Phase M7: an original in the style of a song you like; tabs; delete (asked 2026-11-21)

The owner's ask: "I might like this video … I should be able to copy it and
paste it then the system copies it and only make some small adjustments in our
original to avoid copyright." **Declined as asked, built as an original
instead (agreed the same day).** A copy with small changes is still the same
work in law, and Content ID matches melody and timing, so it would bring
claims and strikes, which is the opposite of the channel's goal. What makes a
song likeable is mostly its style (genre, tempo, instruments, voice, mood,
theme), and style is free to use. So:

**`lyricsFrom: REFERENCE`**, "A song I like", second in "Make a track": paste
one YouTube link (`referenceUrl`; the rules accept youtube.com and youtu.be
only), nothing else to choose. LYRICS:

1. fetches the audio and the video's own details (title, channel, tags,
   description) with yt-dlp, refusing anything over 15 minutes or live
   (`clipforge/media/reference.py`);
2. measures its tempo (`media/beats.py`) and has Whisper hear its words and
   their language, waiting for room on the card like the song stages do;
3. **deletes the audio** (not even the bin keeps it);
4. has the local model describe the sound in words, a general theme of its
   own, a new title and a scene (`decode_reference`, the brief's `BriefSpec`);
5. writes new lyrics from the theme only (`REFERENCE_TASK`). The words heard
   are never given to the writer. The title and channel's words are forbidden
   as names are for trend songs, and **any five words in a row (at least two
   of them more than glue) or any whole line of three or more words shared
   with the original is refused**; the writer is asked once more, then the
   job fails (`shared_phrases`).

**The music model never hears the original**: it gets the description, so it
cannot carry the melody across. **The new song is as long as the original**
(the owner, 2026-11-21), from 30 s to the model's 10 minutes: the writer aims
its verses and breaks at that length, and the music model fills any rest with
music. Fewer than 15 words heard makes an instrumental. The track's
`inspiration` says "In the style of: <title>"; that field is not published.

**The Music page groups the library in tabs**: To listen to, Kept, Discarded,
All, each with its count. It opens on the tab chosen last (remembered on that
device), or on what is waiting to be heard.

**Delete**: each track has Delete, which asks once, and the Discarded tab has
"Delete all N discarded". The rules let an approved member delete a track. The
record goes at once; the file is on the PC, so the worker's tidy pass
(`scheduler/tidy_tracks.py`, every 30 minutes at most) moves every song file
and painted background no track names any more into the bin, where it can be
restored. Files younger than an hour are left alone (SING writes the file
before the record), and an empty library bins nothing, so a query against the
wrong project can never empty the folder. Videos already made from a track
stay; they are clips of their own.

Calls made without asking, open to change:

- Any approved member may delete a track, as they may delete a clip.
- A new song made from a liked one is written in English, whatever the
  original's language.
- The copy check is on words. The melody is kept apart by never giving the
  original to the music model, not by comparing audio afterwards.

## 4. What it costs the rest of the system

- GPU time only. 3 to 7 videos a week is a handful of tracks.
- Disk: a WAV at 44.1 kHz is about 10 MB a minute, kept in `workspace/music/`
  under the existing quota and collector.
- A one-off download of the model weights, a few GB, into the package's own
  folder.

## 5. Guardrails for Phase M4

The owner chose reach (2026-11-15). These keep the reach from costing the
channel its monetisation:

- **YouTube's inauthentic-content policy** (renamed from "repetitious content"
  on 2025-07-15) targets mass-produced, templated output. A run of
  similar-sounding generated tracks with the same visual is that pattern. So:
  - each upload is a track the owner kept, not every track made;
  - tracks go out in themed series with their own playlists;
  - the visual varies by series;
  - the cadence stays inside D15's 3 to 7 videos a week, Shorts included.
- **The channel description** (`youtube assets/README.md`) presents ClipForge as
  a build log and clip feed. Update it to mention the music when M4 ships, so
  new viewers know what they're subscribing to.
- **Disclosure stays on** (`containsSyntheticMedia: true`) for every track video.
- **The model card's commercial-use statement** is the developers' claim
  about their own model. It is not a clearance of what the model learned
  from. That is the same residual risk every generator carries. It is
  recorded here so it is a known choice, not a surprise.
