"""The REMAKE stage: a reviewer's correction becomes a new clip.

## Why this is its own job

The same reason PUBLISH and MUSIC are. A correction is a thing someone decides
*while watching a finished clip*, which is on the far side of a CLIP job that
ended hours earlier and cannot be reopened. Bolting it on as a fifth CLIP stage
would give every harvest job a stage it can never run (decision D10).

## Why it produces a new clip rather than editing one

Because the clip that was reviewed is the clip that was reviewed. A remake is
a second opinion, not an erratum: the reviewer may well prefer the original once
they see the alternative, and the only way that stays possible is for both to
exist. The new one carries ``derivedFromClipId``, so they are relatable without
being confusable.

## Two paths, and what decides between them

**Reframing re-cuts from the source.** A rendered clip has already thrown the
discarded pixels away; no amount of processing puts back the third of the pitch
that was never in the file. So any framing change needs the original media still
on this machine, and says so plainly when the workspace collector has taken it.

**Re-voicing does not.** Swapping the audio leaves the picture untouched, so the
video stream is copied — instant and lossless — and only the audio is rebuilt.
A voice-only remake therefore costs seconds and works long after the source is
gone.

A remake that does both re-cuts first and mixes onto the result, which is why
the two halves of this module are written to compose rather than to alternate.

## The order captions are decided in

Captions are burned into pixels by RENDER, so a new voice makes the existing
ones a lie — they show words nobody is saying. REBUILD is therefore not a
setting of the render but a consequence of it: the narration is synthesised,
transcribed back with Whisper to recover word timings that match what was
actually *said* rather than what was written, and only then is the picture
rendered with captions built from that. Which is why REBUILD re-cuts the picture
even when the framing is unchanged, and why it is the one voice option that
takes a GPU lease.

## The soundtrack

Music is mixed into the rendered audio; nothing keeps a separate track. So every
path that rebuilds the audio destroys it — a re-cut takes the *source video's*
own sound, and a REPLACE narration drops ``[0:a]`` from the graph — and the
clip was still saved with `music=original.music`, claiming a soundtrack the file
did not contain. `_score` puts it back, after the narration rather than before
it, and a remake never fails over it: the picture correction is what was asked
for and is already encoded by the time the music pass runs.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from clipforge_contracts import (
    AppliedMusic,
    AppliedRemake,
    AppliedSplit,
    AppliedVoice,
    Clip,
    ClipLocation,
    ClipPreview,
    Framing,
    FramingMode,
    Lane,
    MusicMode,
    NoteInterpretation,
    ObscureFound,
    ObscureOptions,
    ObscureRegion,
    PanKeyframe,
    Preference,
    RemakeOptions,
    ReviewState,
    SpeechMode,
    StageName,
    Transcript,
    UnsupportedAsk,
    VoiceCaptions,
    VoiceOptions,
)

from clipforge.analysis.feedback import ClipFacts, speakability
from clipforge.analysis.metadata import ClipMetadata, write_metadata
from clipforge.analysis.narrate import reads_as, write_narration
from clipforge.analysis.preferences import (
    apply_to_options,
    dedupe,
    propose,
    propose_obscure,
    standing_guidance,
)
from clipforge.analysis.remake import (
    apply_interpretation,
    describe,
    different_language,
    interpret_note,
)
from clipforge.config import Settings
from clipforge.media.captions import build_ass, group_into_cues
from clipforge.media.ffprobe import MediaInfo, probe
from clipforge.media.framing import FramingError, build_video_chain, resolve_keyframes
from clipforge.media.narration import build_ffmpeg_args as build_narration_args
from clipforge.media.narration import plan_narration
from clipforge.media.obscure import (
    ObscureError,
    describe_region,
    detect_static_regions,
    merge_regions,
)
from clipforge.media.poster import PosterError, extract_poster
from clipforge.media.profiles import RenderProfile, load_profile
from clipforge.media.render import RenderError, RenderRequest, render_clip
from clipforge.media.scoring import apply_music
from clipforge.media.speech import DEFAULT_VOICES, SpeechError, SpeechSynth, kokoro_language
from clipforge.media.split import SplitCutError, cut_part
from clipforge.media.tracking import TrackError, plan_track
from clipforge.media.vision import VISION_VRAM_MB, VisualContext, look
from clipforge.media.workspace import Workspace
from clipforge.models.broker import InsufficientVramError
from clipforge.models.ollama import OllamaClient
from clipforge.models.whisper import model_version
from clipforge.observability import get_logger
from clipforge.stages.base import StageContext, StageOutcome
from clipforge.stages.lineage import (
    inherited_framing,
    inherited_mode,
    inherited_profile,
    parent_window,
)
from clipforge.stages.splitting import (
    MIN_PART_SEC,
    Part,
    SplitError,
    SplitPlan,
    clock,
    part_music,
    part_title,
    part_voice,
    plan_split,
    slice_keyframes,
)
from clipforge.store.blobs import BlobStore
from clipforge.store.firestore import (
    CandidateStore,
    ClipStore,
    PreferenceStore,
    SourceStore,
)
from clipforge.store.transcripts import TranscriptArchive

log = get_logger(__name__)

__all__ = ["RemakeStage", "RemakeStageError"]

# Reading one short note. Far smaller than a full analysis run, but it is the
# same model, so it takes the same lease against the same budget.
NOTE_LLM_VRAM_MB = 3600

# The ceiling on the narration mix, the same one media/render.py puts on a
# render because the worst case is the same work: one ffmpeg pass over one clip.
# The mix measures in seconds, so this is not a deadline anyone is expected to
# meet — it is what stops a wedged ffmpeg becoming an immortal job. Nothing else
# would stop it: the reaper deliberately leaves alone any job its own worker is
# still running (JobStore.reap), so a process that never exits holds its lease
# for as long as the worker lives.
_MIX_TIMEOUT_S = 1800.0

# What to tell the reviewer about each thing the system cannot do. Phrased as an
# answer to the person who asked, not as a capability gap, because that is what
# they are reading: a sentence next to a clip that is missing something.
_UNSUPPORTED_WORDING: dict[UnsupportedAsk, str] = {
    # These two are absorbed rather than refused — `apply_interpretation` turns
    # either of them into a request to look for the mark and hide it. The
    # wording survives for a reading that somehow reaches here with hiding
    # switched off, and says what to do about it rather than apologising.
    UnsupportedAsk.REMOVE_WATERMARK: (
        "a watermark or channel bug can be hidden now — ask again with "
        '"blur" or "hide" in the note, or draw a box on the clip page'
    ),
    UnsupportedAsk.REMOVE_OVERLAY_TEXT: (
        "burnt-in text can be covered now, though not removed — ask again with "
        '"blur" or "hide" in the note, or draw a box over it on the clip page'
    ),
    # A remake carries the soundtrack the clip already has, so this is narrower
    # than it used to read: keeping is not changing. Said this way because a
    # reviewer who asks for a different track and is told "the music is a
    # separate job" reasonably fears the track they have is about to be lost.
    UnsupportedAsk.CHANGE_MUSIC: (
        "this remake keeps the soundtrack the clip already has; swapping it for a "
        "different track is a separate job \u2014 use Add music on the clip page"
    ),
    UnsupportedAsk.ZOOM_ON_SUBJECT: (
        "zooming onto a particular subject is not supported; the closest is "
        "Follow the action, which moves the window to wherever the motion is"
    ),
    UnsupportedAsk.SLOW_MOTION: "changing the speed of the footage is not supported",
    UnsupportedAsk.REORDER_OR_CUT_MIDDLE: (
        "joining the pieces either side of a cut, or reordering them, is not supported "
        "\u2014 the clip can be split into separate parts, or its start and end moved"
    ),
    UnsupportedAsk.COLOUR_OR_GRADE: "colour and grading changes are not supported",
    UnsupportedAsk.SOMETHING_ELSE: ("part of that request is not something ClipForge can do yet"),
}


class Aligned(Protocol):
    """The one field of a transcription result this stage reads."""

    @property
    def transcript(self) -> Transcript: ...


class Aligner(Protocol):
    """The sliver of `WhisperTranscriber` this stage uses.

    A Protocol rather than the class, so a test can rebuild captions without
    CUDA and so this module does not import the GPU extra merely to state a
    type. Narrow on purpose: everything else Whisper offers — speech spans,
    realtime factor, VRAM peaks — belongs to TRANSCRIBE, not here.
    """

    def transcribe(
        self, audio_path: Path, *, source_id: str, language: str | None = None
    ) -> Aligned: ...


class RemakeStageError(RuntimeError):
    """The remake cannot be produced as asked. Never retryable.

    Every failure here is a property of the request or of what is on disk — a
    source the collector has taken, a language with no voice, a framing mode
    with no keyframes — and a retry reproduces each of them exactly while
    spending the time again.
    """


@dataclass
class _Run:
    """Everything one remake learns about itself, and nothing another may see.

    This was five attributes on the stage. The worker runs `cpu_lane_depth`
    jobs at once (three by default) through **one** registry, so one
    `RemakeStage` instance serves all of them, and two remakes running together
    shared every field here.

    It showed up first as noise — two clips finished a minute apart, each
    carrying the other's warning as well as its own, the same sentence twice.
    The expensive half was silent: `visual` is the look at the footage, cached
    behind `looked` so a minute of vision model is paid once per run. Whichever
    job looked first filled it, and the other one then narrated **its own clip
    from the other clip's frames** — and when both are cuts of the same source,
    nothing about the result looks wrong.

    Thread-local rather than threaded through every helper: the pool gives each
    job a thread of its own, `run` resets at the top, and the alternative is a
    context argument on a dozen private methods that exist to be readable.
    """

    notes: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)
    obscure_where: str | None = None
    visual: VisualContext | None = None
    looked: bool = False


@dataclass(frozen=True)
class _Cut:
    """Where in the source this remake takes its picture from."""

    start_sec: float
    end_sec: float

    @property
    def duration_sec(self) -> float:
        return max(0.0, self.end_sec - self.start_sec)


@dataclass(frozen=True)
class _Picture:
    """The rendered video, and the decisions that are only visible in it.

    A tuple would do for two of these and stopped doing when the third arrived:
    what was hidden has to reach `AppliedRemake`, and a reviewer correcting a
    box that landed two percent high needs the coordinates that were used, not
    the ones that were asked for.
    """

    path: Path
    keyframes: list[PanKeyframe]
    # The framing this picture actually has, which is not always the framing
    # the request named — a request that says nothing inherits the parent's.
    # Recorded from here rather than re-derived in `_publish`, because the two
    # disagreeing is exactly the bug this field exists to stop.
    mode: FramingMode
    # Empty when nothing was hidden, which includes the voice-only path — that
    # copies the reviewed picture wholesale, so whatever was hidden in it was
    # hidden by an earlier job and is not this remake's to claim.
    obscured: list[ObscureRegion]
    # Whether this was rendered from the source, or is the reviewed file handed
    # straight on. Read by `_score`: a soundtrack is mixed into the rendered
    # audio, so it survives exactly as long as that particular file does, and a
    # re-cut takes its audio from the source video instead.
    recut: bool


class RemakeStage:
    """Re-cut, re-frame and re-voice one clip, into a new one."""

    name = StageName.REMAKE
    # The CPU lane, like RENDER and MUSIC. It may take a GPU lease part-way
    # through — to read a note, or to re-align rebuilt captions — and takes it
    # through the broker like everything else rather than by occupying the GPU
    # lane for a job that is mostly ffmpeg.
    lane = Lane.CPU

    def __init__(
        self,
        *,
        settings: Settings,
        clips: ClipStore,
        candidates: CandidateStore,
        sources: SourceStore,
        archive: TranscriptArchive,
        workspace: Workspace,
        blobs: BlobStore,
        preferences: PreferenceStore | None = None,
        speech: SpeechSynth | None = None,
        transcriber: Aligner | None = None,
        client_factory: Callable[[], OllamaClient] | None = None,
    ) -> None:
        self._settings = settings
        self._clips = clips
        self._candidates = candidates
        self._sources = sources
        self._archive = archive
        self._workspace = workspace
        self._blobs = blobs
        self._preferences = preferences
        self._speech = speech
        self._transcriber = transcriber
        self._client_factory = client_factory
        # See `_Run`. One instance of this stage serves every REMAKE job the
        # worker runs, several at a time, so none of what a run learns can live
        # on `self`.
        self._local = threading.local()

    # ── What this run knows ──────────────────────────────────────────────────

    @property
    def _run(self) -> _Run:
        """This thread's record, created on first ask."""
        state: _Run | None = getattr(self._local, "state", None)
        if state is None:
            state = _Run()
            self._local.state = state
        return state

    @property
    def _notes(self) -> list[str]:
        """Anything the stage downgraded rather than refused.

        Surfaced in the outcome, so a clip that came back missing something
        says why — the alternative is a reviewer looking at an uncaptioned clip
        with no explanation anywhere.
        """
        return self._run.notes

    @property
    def _refusals(self) -> list[str]:
        """Parts of the request understood and NOT carried out.

        Distinct from `_notes`, which is for things that were done but may
        disappoint.
        """
        return self._run.refusals

    @property
    def _obscure_where(self) -> str | None:
        """A corner the note named for detection to search in, if it named one."""
        return self._run.obscure_where

    @_obscure_where.setter
    def _obscure_where(self, value: str | None) -> None:
        self._run.obscure_where = value

    @property
    def _visual(self) -> VisualContext | None:
        """One look at the footage per run, shared by everything that writes
        words about it. A minute is affordable once and not three times."""
        return self._run.visual

    @_visual.setter
    def _visual(self, value: VisualContext | None) -> None:
        self._run.visual = value

    @property
    def _looked(self) -> bool:
        return self._run.looked

    @_looked.setter
    def _looked(self, value: bool) -> None:
        self._run.looked = value

    # ── Saying what happened ─────────────────────────────────────────────────

    def _note(self, sentence: str) -> None:
        """Record something that was done but is likely to disappoint.

        Cut to the contract's own ceiling, and that is the whole reason this is
        a method rather than a `list.append`. `Warning` and `Refusal` are
        strings of at most 300 characters, validated where `AppliedRemake` is
        constructed — which is after the render, after the blob upload and after
        the poster. An interpolated failure message routinely runs past 300
        (yt-dlp's are paragraphs), and the cost of exceeding it is not a
        truncated sentence but the loss of a clip that was already made.
        """
        note = sentence[:300]
        # Said once. Two identical warnings carry no more than one and read
        # like a bug, which is what they were before the state moved off the
        # stage: the duplicate a reviewer saw was the other job's copy.
        if note not in self._notes:
            self._notes.append(note)

    def _refuse(self, sentence: str) -> None:
        """Record a part of the request understood and not carried out.

        Cut at 300 for the reason given in `_note`.
        """
        self._refusals.append(sentence[:300])

    # ── Entry point ──────────────────────────────────────────────────────────

    def run(self, context: StageContext) -> StageOutcome:
        job = context.job
        options = job.remake_options
        if options is None or not job.clip_id:
            raise RemakeStageError("a REMAKE job needs a clipId and remakeOptions")

        original = self._clips.get(job.clip_id)
        if original is None:
            raise RemakeStageError(f"no such clip: {job.clip_id}")

        # Per run, and **before anything writes to it**. This used to sit below
        # `_resolve`, which is where refusals and conflicts are recorded — so
        # every one of them was collected and then thrown away a line later,
        # and the live clips show it: a remake whose note asked for a watermark
        # to be removed reached the reviewer with `refusals: null`, which is
        # exactly the silence the field exists to prevent. The stage is
        # long-lived and reused across jobs, so the reset cannot simply be
        # dropped either. What it resets is this thread's record; see `_Run`.
        self._local.state = _Run()

        accepted = self._accepted_preferences(original)
        resolved, interpretation = self._resolve(context, options, original, accepted)
        resolved, used = _prefill(resolved, accepted)
        # Before the cut is computed, because parts reaching outside the clip
        # widen it, and before anything renders, so parts that cannot be cut are
        # refused in seconds rather than after a re-cut and a narration.
        resolved, split = self._plan_split(original, resolved)
        cut = self._cut(original, resolved)
        profile = load_profile(resolved.profile or inherited_profile(original))

        # **A re-cut rebuilds the soundtrack from the source, and the source is
        # not what this clip sounds like.** Re-voicing leaves the picture alone
        # and re-cutting leaves the voice alone, which was fine while a re-cut
        # only happened when someone asked for different framing — the clip
        # being corrected was nearly always the one RENDER made. Hiding a logo
        # re-cuts too, and the first two real ones took an English clip, put the
        # French commentary back, and said nothing about it.
        #
        # Gated on the things that force a re-cut *regardless* of the voice.
        # Including the voice itself in that test would make inheriting one the
        # reason to re-cut, and a voice-only remake would start re-encoding a
        # picture nobody complained about.
        recutting = (
            resolved.framing is not None
            or bool(resolved.start_delta_sec or resolved.end_delta_sec)
            or (
                resolved.obscure is not None and (resolved.obscure.auto or resolved.obscure.regions)
            )
        )
        if recutting and resolved.voice is None:
            inherited = _inherited_voice(original)
            if inherited is not None:
                resolved.voice = inherited
                log.info("remake.voice_inherited", language=inherited.language)
                if resolved.start_delta_sec or resolved.end_delta_sec:
                    # Reusing the words is right when the window is the same and
                    # a guess when it is not. Said out loud rather than silently
                    # re-derived, because re-deriving is what lost them.
                    self._note(
                        "the narration from the previous version was reused and the cut has "
                        "moved, so the words may no longer line up with the picture"
                    )

        clip_id = uuid.uuid4().hex
        scratch = self._workspace.tmp_dir / f"remake-{clip_id}"
        scratch.mkdir(parents=True, exist_ok=True)

        try:
            voice, utterance_text = self._narrate(context, resolved.voice, original, cut, scratch)
            picture = self._picture(
                context, resolved, original, cut, profile, scratch, voice, utterance_text
            )
            final, spoke = self._mix(resolved.voice, picture.path, voice, original, cut, scratch)
            # After the voice and before anything that writes words, because the
            # music has to be mixed onto the finished narration rather than
            # under something that will replace it. See `_score`.
            final, music = self._score(
                context,
                options=resolved,
                original=original,
                final=final,
                recut=picture.recut,
                spoke=spoke,
                scratch=scratch,
            )
            metadata = self._metadata(context, original, cut, voice, utterance_text)
            if split is not None:
                outcome, made = self._publish_parts(
                    context,
                    split=split,
                    clip_id=clip_id,
                    original=original,
                    final=final,
                    profile=profile,
                    options=resolved,
                    interpretation=interpretation,
                    picture=picture,
                    voice=voice,
                    music=music,
                    cut=cut,
                    scratch=scratch,
                    metadata=metadata,
                )
            else:
                outcome = self._publish(
                    context,
                    clip_id=clip_id,
                    original=original,
                    final=final,
                    profile=profile,
                    options=resolved,
                    interpretation=interpretation,
                    keyframes=picture.keyframes,
                    obscured=picture.obscured,
                    framing_mode=picture.mode,
                    voice=voice,
                    music=music,
                    cut=cut,
                    scratch=scratch,
                    metadata=metadata,
                )
                made = clip_id
            # After the clip exists, never before. Learning is a bonus pass over
            # a finished result — a model that is unreachable, slow or unhelpful
            # must cost the lesson and nothing else.
            self._learn(context, made, original, resolved, used, picture.obscured)
            return outcome
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    # ── Reading the request ──────────────────────────────────────────────────

    def _resolve(
        self,
        context: StageContext,
        options: RemakeOptions,
        original: Clip,
        accepted: list[Preference],
    ) -> tuple[RemakeOptions, NoteInterpretation | None]:
        """Fold any note into the request, leaving stated fields alone."""
        note = (options.notes or "").strip()
        if not note or not options.interpret_notes:
            return options, None

        client = self._ollama()
        if client is None or not client.is_available():
            log.info("remake.no_model", reason="ollama unreachable")
            return options, NoteInterpretation(
                understood=False,
                summary=(
                    "The local model was not reachable, so the note was recorded but not "
                    "acted on. The remake used only the settings chosen explicitly."
                ),
                model=None,
            )

        try:
            with context.broker.acquire(f"ollama:{client.model}", NOTE_LLM_VRAM_MB):
                answer, interpretation = interpret_note(
                    client,
                    note,
                    options=options,
                    duration_sec=original.duration_sec,
                    # What this reviewer has already taught. Shown so they do
                    # not have to say it again to be understood, and so the
                    # model does not read a note as contradicting a rule it is
                    # merely silent about.
                    standing=standing_guidance(accepted),
                )
        except InsufficientVramError as exc:
            # The note is optional enrichment — it may only fill gaps the reviewer
            # left. Letting a busy GPU abort the whole stage would destroy the work
            # that *was* fully specified, and on a job with one attempt that is
            # permanent. The broker is built with no wait, so this fires whenever
            # another model happens to be resident.
            log.info("remake.note_no_vram", error=str(exc))
            return options, NoteInterpretation(
                understood=False,
                summary=(
                    "There was not enough free VRAM to read the note, so it was recorded "
                    "but not acted on. The remake used only the settings chosen explicitly."
                ),
                model=None,
            )
        applied = apply_interpretation(options, answer)

        # Anything the note asked for that no control can express. Recorded on
        # the clip rather than dropped: a reviewer who asks for a watermark to
        # be removed and gets back a clip with the watermark on it cannot tell a
        # refusal from a misunderstanding from a bug.
        self._obscure_where = applied.obscure_where
        for ask in (answer.unsupported if answer else None) or []:
            if ask in applied.absorbed:
                # The model filed it as impossible and it is not. Refusing it
                # here would tell the reviewer their request was declined in the
                # same clip that carries it out — which is how three real notes
                # asking for a logo to be blurred were answered before this.
                continue
            self._refuse(_UNSUPPORTED_WORDING[ask])
        # A conflict is not a refusal: the remake was made, it just resolved an
        # argument between the note and the form. The reviewer still needs to
        # see which side won.
        for conflict in applied.conflicts:
            self._note(conflict)

        return applied.options, NoteInterpretation(
            understood=interpretation.understood,
            # Rebuilt from what was actually applied. The model's own wording
            # describes its answer, and the topics gate discards part of that
            # answer afterwards.
            summary=describe(answer, applied),
            model=interpretation.model,
        )

    def _accepted_preferences(self, original: Clip) -> list[Preference]:
        """What has already been learned about this kind of clip."""
        if self._preferences is None:
            return []
        try:
            return self._preferences.accepted_for_source(original.source_id)
        except Exception as exc:  # noqa: BLE001 - a remake must not fail over this
            log.warning("remake.preferences_unreadable", error=str(exc))
            return []

    def _learn(
        self,
        context: StageContext,
        clip_id: str,
        original: Clip,
        resolved: RemakeOptions,
        used: list[Preference],
        obscured: list[ObscureRegion],
    ) -> None:
        """Ask what generalises, and record it as a proposal.

        Only after a remake that actually carried feedback: a correction made
        entirely with the controls, with nothing written, teaches nothing a
        default could not already express. And nothing here is applied — a
        proposal sits until a human accepts it, because a wrong standing rule
        shapes every later clip and the reviewer has no reason to suspect it.
        """
        if self._preferences is None:
            return
        try:
            self._preferences.mark_applied(used)
        except Exception as exc:  # noqa: BLE001
            log.warning("remake.preference_count_failed", error=str(exc))

        try:
            known = self._preferences.for_source(original.source_id)
        except Exception as exc:  # noqa: BLE001
            log.info("remake.learning_skipped", error=str(exc))
            return

        # Rectangles first, and without a model or a note. A reviewer who ticked
        # the box and got three marks found has taught something durable about
        # the channel, and no sentence was involved in any of it.
        if obscured:
            regions = propose_obscure(obscured, clip=original, uid=context.job.uid, known=known)
            if regions:
                self._preferences.save_all(regions)
                known = [*known, *regions]
                log.info("remake.learned_regions", marks=len(obscured))

        note = (resolved.notes or "").strip()
        if not note or not resolved.interpret_notes:
            return

        client = self._ollama()
        if client is None or not client.is_available():
            return

        # The clip this remake just made, not the one it was made from. Reading
        # `original.remake` here meant learning saw the PREVIOUS correction's
        # record — and on a first correction, of a clip RENDER had made, saw
        # None and returned without ever asking. Learning has therefore never
        # run on the case it exists for.
        saved = self._clips.get(clip_id)
        applied = saved.remake if saved else None
        if applied is None:
            return

        source = self._sources.get(original.source_id) if original.source_id else None
        try:
            with context.broker.acquire(f"ollama:{client.model}", NOTE_LLM_VRAM_MB):
                proposed = propose(
                    client,
                    note=note,
                    applied=applied,
                    clip=original,
                    source_title=source.title if source else None,
                    known=known,
                    uid=context.job.uid,
                )
            fresh = dedupe(proposed, known)
            self._preferences.save_all(fresh)
            if fresh:
                log.info(
                    "remake.learned",
                    count=len(fresh),
                    lessons=[p.lesson[:80] for p in fresh],
                )
        except (InsufficientVramError, Exception) as exc:  # noqa: BLE001
            log.info("remake.learning_skipped", error=str(exc))

    def _cut(self, original: Clip, options: RemakeOptions) -> _Cut:
        """Where in the source to take the picture from, after any nudge.

        Nudges are relative to **the clip being watched**, not to the candidate
        that started the lineage. A remake of a remake must therefore start from
        the window its parent actually used, which is why `_publish` records
        `startSec`/`endSec` on every clip it makes.

        Without that, a second nudge silently discarded the first: every
        generation resolved back through `candidateId` — which is copied onto
        each new clip — to the same original window. Worse in the voice-only
        path, where the picture is copied rather than re-cut: the mix is capped
        at the computed window, so a clip that had been *lengthened* was
        silently truncated back, losing footage the reviewer had approved.

        The candidate remains the fallback, and the only source of truth for a
        clip that RENDER made.
        """
        base_start, base_end = self._base_window(original)

        start = max(0.0, base_start + float(options.start_delta_sec or 0.0))
        end = base_end + float(options.end_delta_sec or 0.0)
        if end - start < 1.0:
            raise RemakeStageError(
                f"those nudges leave a clip of {end - start:.1f}s. "
                "Start and end have moved past each other."
            )
        return _Cut(start_sec=start, end_sec=end)

    def _base_window(self, original: Clip) -> tuple[float, float]:
        """Where in the source the clip being corrected was cut from. See `_cut`."""
        window = parent_window(original)
        if window is None:
            candidate = self._candidates.get(original.candidate_id)
            if candidate is None:
                raise RemakeStageError(
                    "this clip's candidate is gone, and it is the only record of where in the "
                    "source the clip was cut from. A remake cannot re-cut without it."
                )
            window = (candidate.start_sec, candidate.end_sec)
        return window

    # ── Splitting ────────────────────────────────────────────────────────────

    def _plan_split(
        self, original: Clip, options: RemakeOptions
    ) -> tuple[RemakeOptions, SplitPlan | None]:
        """Check the parts, and widen the window just enough to cover them.

        The parts say exactly what is cut, so they replace any trim rather than
        composing with it — two ways of saying where a clip starts cannot both
        be honoured. Said out loud when a trim is overruled, because the
        reviewer set it and will otherwise wonder where it went.

        Returns a copy of the options rather than editing them: they belong to
        the job, and the runner writes the job back.
        """
        if not options.splits:
            return options, None
        base_start, base_end = self._base_window(original)
        try:
            plan = plan_split(options.splits, clip_sec=base_end - base_start)
        except SplitError as exc:
            raise RemakeStageError(str(exc)) from exc

        stated = (float(options.start_delta_sec or 0.0), float(options.end_delta_sec or 0.0))
        if any(stated) and stated != (plan.start_delta_sec, plan.end_delta_sec):
            self._note("the trim was not used: each part's own start and end say what is cut")

        if plan.start_delta_sec or plan.end_delta_sec:
            # Checked here rather than left to the re-cut, whose own message is
            # about framing and would send the reviewer looking in the wrong place.
            try:
                self._source_media(original)
            except RemakeStageError as exc:
                raise RemakeStageError(
                    "a part reaches outside the clip, which means cutting more footage from "
                    "the original video, and it is no longer on this machine. Keep every part "
                    f"between 0:00 and {clock(base_end - base_start)}, or re-ingest the source."
                ) from exc

        widened = options.model_copy(
            update={
                "start_delta_sec": plan.start_delta_sec,
                "end_delta_sec": plan.end_delta_sec,
            }
        )
        return widened, plan

    def _publish_parts(
        self,
        context: StageContext,
        *,
        split: SplitPlan,
        clip_id: str,
        original: Clip,
        final: Path,
        profile: RenderProfile,
        options: RemakeOptions,
        interpretation: NoteInterpretation | None,
        picture: _Picture,
        voice: AppliedVoice | None,
        music: AppliedMusic | None,
        cut: _Cut,
        scratch: Path,
        metadata: ClipMetadata | None,
    ) -> tuple[StageOutcome, str]:
        """Cut the finished remake into its parts, and save each as a clip.

        Two or more parts are separate clips, each starting a lineage of its
        own: sharing the parent's would make them versions of one clip, and the
        review queue shows only the newest version of each — the other parts
        would vanish, and approving one would settle the rest as superseded.
        One part is the same clip made shorter, and stays in its lineage.
        """
        base_start, _ = self._base_window(original)
        # Where the file's first frame sits on the reviewer's timeline. The
        # plan's own start delta, unless the source begins before the window
        # could reach that far back.
        offset = cut.start_sec - base_start
        length = probe(final, ffprobe_bin=self._settings.ffprobe_bin).duration_sec

        made: list[str] = []
        first: StageOutcome | None = None
        for part in split.parts:
            start = part.start_sec - offset
            end = min(part.end_sec - offset, length)
            if start < -0.05:
                raise RemakeStageError(
                    f"part {part.index} starts at {clock(part.start_sec)}, which is before the "
                    "video it comes from begins"
                )
            start = max(0.0, start)
            if end - start < MIN_PART_SEC:
                raise RemakeStageError(
                    f"part {part.index} ({clock(part.start_sec)} to {clock(part.end_sec)}) lies "
                    "past the end of the video it comes from, which stops at "
                    f"{clock(offset + length)}"
                )
            try:
                path = cut_part(
                    final,
                    scratch / f"part-{part.index}.mp4",
                    start_sec=start,
                    end_sec=end,
                    ffmpeg_bin=self._settings.ffmpeg_bin,
                )
            except SplitCutError as exc:
                raise RemakeStageError(f"part {part.index}: {exc}") from exc

            part_id = clip_id if part.index == 1 else uuid.uuid4().hex
            outcome = self._publish(
                context,
                clip_id=part_id,
                original=original,
                final=path,
                profile=profile,
                options=options,
                interpretation=interpretation,
                keyframes=slice_keyframes(picture.keyframes, start, end),
                obscured=picture.obscured,
                framing_mode=picture.mode,
                voice=part_voice(voice),
                music=part_music(music, start),
                cut=_Cut(start_sec=cut.start_sec + start, end_sec=cut.start_sec + end),
                scratch=scratch,
                metadata=metadata,
                part=part if split.several else None,
            )
            first = first or outcome
            made.append(part_id)

        if first is None:  # pragma: no cover - plan_split refuses an empty list
            raise RemakeStageError("no parts were cut")
        if split.several:
            said = f"split into {len(made)} parts"
        else:
            only = split.parts[0]
            said = f"cut from {clock(only.start_sec)} to {clock(only.end_sec)}"
        return (
            StageOutcome(
                detail=f"{first.detail}; {said}" if first.detail else said,
                metadata={"clipId": made[0], "clipIds": made},
            ),
            made[0],
        )

    # ── The voice ────────────────────────────────────────────────────────────

    def _source_title(self, original: Clip) -> str | None:
        """What the video this was cut from is called.

        The one piece of context nothing else supplies: a transcript does not
        say which match it is and the pictures rarely do either, but "Le Bayern
        fait le show a domicile - LDC 2026/2027" says both.
        """
        if not original.source_id:
            return None
        source = self._sources.get(original.source_id)
        return source.title if source is not None else None

    def _metadata(
        self,
        context: StageContext,
        original: Clip,
        cut: _Cut,
        voice: AppliedVoice | None,
        spoken_text: str,
    ) -> ClipMetadata | None:
        """Rewrite the title, description and tags when the language moved.

        Asked for by the reviewer in as many words: *"when I change to English
        all descriptions and titles and tags should also be changed"*. It is not
        a nicety. A clip re-voiced into English keeps a French title, so it goes
        to an English-speaking feed under a line nobody there can read — and
        the title it kept was a fragment of raw transcript anyway.

        Only when a voice was produced. A reframe or a blur changes nothing
        anyone reads, and regenerating on every correction would mean a title
        that drifts each time somebody nudges a crop.
        """
        if voice is None:
            return None
        client = self._ollama()
        if client is None or not client.is_available():
            return None

        # **Outside the lease, and that is not a style choice.** `_look` takes a
        # lease of its own, and the broker's lock is not reentrant, so calling
        # it from inside this block is a self-deadlock — the thread waits
        # forever for a lock it is already holding.
        #
        # It looked safe because the narration usually looks first and `_look`
        # caches. It does not always: a clip that already speaks the language
        # asked for skips the translation branch entirely, never looks, and this
        # is then the first call. That is exactly what happened — a remake of an
        # English clip into English ran for fifty-five minutes, had its lease
        # expire, was reclaimed, and started again.
        visual = self._look(context, original, cut)

        try:
            with context.broker.acquire(f"ollama:{client.model}", NOTE_LLM_VRAM_MB):
                written = write_metadata(
                    client,
                    language=voice.language,
                    spoken_text=spoken_text,
                    duration_sec=cut.duration_sec,
                    visual=visual,
                    source_title=self._source_title(original),
                )
        except InsufficientVramError as exc:
            # A clip with a stale title is worth far more than no clip.
            log.info("remake.metadata_no_vram", error=str(exc))
            return None

        if written is not None and written.unverified:
            # Published as written, because a sentence cannot be filtered the
            # way a tag list can without leaving a hole in it. Said out loud
            # instead: a description that named the Europa League on a Champions
            # League tie went out silently, and the reviewer had no way to know
            # which words nothing stood behind.
            self._note(
                "the description mentions "
                + ", ".join(written.unverified[:4])
                + " — nothing in the clip or its source says so, so check before publishing"
            )
        return written

    def _look(self, context: StageContext, original: Clip, cut: _Cut) -> VisualContext | None:
        """What the footage actually shows, once per run.

        Everything that writes words about this clip wants it — the narration,
        the title, the tags — and it costs about a minute, so it is computed on
        first ask and kept. Failure is always None: a clip narrated without
        having looked is the behaviour that existed before this, and it is worth
        far more than a job that failed because a vision model was busy.
        """
        if self._looked:
            return self._visual
        self._looked = True

        model = (self._settings.vision_model or "").strip()
        if not model:
            return None
        client = self._ollama()
        if client is None or not client.is_available():
            return None
        try:
            source = self._source_media(original)
        except RemakeStageError:
            # The collector has taken the source. A voice-only remake of an old
            # clip is exactly when this happens, and it still has a transcript.
            return None

        try:
            with context.broker.acquire(f"ollama:{model}", VISION_VRAM_MB):
                self._visual = look(
                    source,
                    start_sec=cut.start_sec,
                    end_sec=cut.end_sec,
                    client=client,
                    model=model,
                    frames=self._settings.vision_frames,
                    ffmpeg_bin=self._settings.ffmpeg_bin,
                )
        except InsufficientVramError as exc:
            log.info("remake.vision_no_vram", error=str(exc))
        return self._visual

    def _narrate(
        self,
        context: StageContext,
        voice: VoiceOptions | None,
        original: Clip,
        cut: _Cut,
        scratch: Path,
    ) -> tuple[AppliedVoice | None, str]:
        """Synthesise the narration, translating first when asked.

        Returns the provenance and the spoken text — the latter separately
        because the caption rebuild needs the words, and they are not
        necessarily the words that were requested.
        """
        if voice is None:
            return None, ""

        if self._speech is None:
            raise RemakeStageError(
                "this worker has no speech synthesiser configured. "
                "Install it with: uv sync --project apps/worker --extra speech"
            )

        script = (voice.script or "").strip()
        translated = False
        from_transcript = False
        already_speaks: str | None = None
        if not script:
            script, from_transcript = self._spoken_words(original, cut)
            # What those words are already in, when it is known. A clip that has
            # been re-voiced records the language it was re-voiced into, so
            # asking for that language again is a request to do nothing — and
            # doing nothing is the correct answer, not a failure.
            already_speaks = self._spoken_language(original)

        # Is this worth saying at all? Every check here exists because a clip
        # shipped without it: a hallucinated "thanks for watching" over a goal,
        # a feedback note read aloud, two words of commentary stretched into a
        # narration. See clipforge.analysis.feedback.
        verdict = speakability(script, self._facts(original, cut), from_transcript=from_transcript)
        for warning in verdict.warnings:
            self._note(warning)
        if not verdict.ok:
            raise RemakeStageError(verdict.refusal or "there is nothing worth narrating here")

        if voice.translate and script and not different_language(already_speaks, voice.language):
            # Already in the language asked for. Nothing to do, and doing it
            # anyway hands the model English and asks for English, which returns
            # the same text and used to fail the whole remake with a message
            # blaming the transcript.
            self._note(
                f"this clip already speaks {voice.language}, so the words were kept as they were"
            )
        elif voice.translate and script:
            client = self._ollama()
            if client is None or not client.is_available():
                raise RemakeStageError(
                    "a new language was asked for but the local model is not reachable. "
                    "Speaking the original words with another language's voice produces "
                    "something no listener wants, so this stops rather than guessing."
                )

            # **Look before writing.** This used to be a translation, and a
            # translation's job is fidelity: handed "tres mal a beaude glim
            # cette frappe" it faithfully produced "very bad beauty glim this
            # pure left lateral munitions shot" and a synthesiser read it out
            # over a goal. A writer holding the same words AND a description of
            # the pictures has both the licence and the evidence to write the
            # sentence the commentator was obviously saying.
            visual = self._look(context, original, cut)
            try:
                with context.broker.acquire(f"ollama:{client.model}", NOTE_LLM_VRAM_MB):
                    written = write_narration(
                        client,
                        transcript=script,
                        target_language=voice.language,
                        duration_sec=cut.duration_sec,
                        visual=visual,
                        source_title=self._source_title(original),
                    )
            except InsufficientVramError as exc:
                # Load-bearing, unlike the note: speaking the original words
                # with another language's voice is not a degraded result, it is
                # a wrong one. Refuse, and say what to do about it.
                raise RemakeStageError(
                    f"there was not enough free VRAM to write the narration ({exc}). "
                    "Wait for the running job to finish, or write the script by hand."
                ) from exc

            if written is None:
                raise RemakeStageError(
                    f"the narration for {voice.language} could not be written. Nothing was "
                    "narrated. Write the line you want spoken, or keep the clip's own audio."
                )
            # The model is not a witness to its own output: handed French and
            # asked for English, a 4B returns the French and reports success.
            # This is counted, not asked.
            if not reads_as(written.script, voice.language):
                raise RemakeStageError(
                    f"what came back does not read as {voice.language}, which happens when "
                    "the clip's own words are too rough to work from. Nothing was narrated. "
                    "Write the line you want spoken, or keep the clip's own audio."
                )
            if not written.from_transcript:
                self._note(
                    "the clip's own commentary transcribed too poorly to carry across, so "
                    "the narration was written from what is on screen as well"
                )
            if written.echoed:
                # Said plainly, because it is the difference between a clip
                # worth posting and one nobody watches to the end, and it is
                # invisible in a transcript that reads as perfectly good
                # English.
                self._note(
                    "the narration mostly describes what is already on the screen, which is "
                    "dull to listen to — write the line you want spoken to fix it"
                )
            script = written.script
            translated = True

        destination = scratch / "narration.wav"
        try:
            utterance = self._speech.speak(
                script,
                voice=voice.voice,
                language=voice.language,
                speed=float(voice.speed or 1.0),
                destination=destination,
            )
        except SpeechError as exc:
            raise RemakeStageError(str(exc)) from exc

        return (
            AppliedVoice(
                mode=voice.mode,
                voice=utterance.voice,
                language=utterance.language,
                engine=utterance.engine,
                translated=translated,
                spoken_text=utterance.text[:4000],
                speech_duration_sec=round(utterance.duration_sec, 3),
            ),
            utterance.text,
        )

    def _facts(self, original: Clip, cut: _Cut) -> ClipFacts:
        """What is true about this clip, for the feedback layer to reason about."""
        transcript = self._transcript(original)
        words = (
            [
                word
                for segment in transcript.segments
                for word in (segment.words or [])
                if word.end_sec > cut.start_sec and word.start_sec < cut.end_sec
            ]
            if transcript is not None
            else []
        )
        scored = [w.probability for w in words if w.probability is not None]
        previous = original.remake.voice if original.remake else None
        source = self._sources.get(original.source_id) if original.source_id else None
        return ClipFacts(
            duration_sec=float(original.duration_sec or cut.duration_sec),
            spoken_language=(
                previous.language if previous else (transcript.language if transcript else None)
            ),
            source_language=transcript.language if transcript else None,
            word_count=len(words),
            mean_confidence=(sum(scored) / len(scored)) if scored else None,
            source_available=bool(
                source and source.local_path and Path(source.local_path).is_file()
            ),
            can_speak=self._speech is not None,
            can_rebuild_captions=self._transcriber is not None,
            is_derived=bool(original.derived_from_clip_id),
        )

    def _spoken_language(self, original: Clip) -> str | None:
        """The language this clip's words are already in, when that is known.

        Only a clip that has been re-voiced knows: the source transcript's
        language is not recorded against the cut, so for a clip RENDER made this
        is None and the translation runs as it always did.
        """
        previous = original.remake.voice if original.remake else None
        return previous.language if previous is not None and previous.spoken_text else None

    def _spoken_words(self, original: Clip, cut: _Cut) -> tuple[str, bool]:
        """What this clip says, and whether the words came from the recogniser.

        A clip that has already been re-voiced says whatever its narration says,
        and `AppliedVoice.spokenText` is the exact text a synthesiser was given
        — so for a derived clip that is the truth, and it is also clean,
        punctuated prose rather than ASR output.

        Reading the source transcript instead was how a remake of a Spanish clip
        went back to the original French: the lineage resets to the footage on
        every generation, so translating "the clip" translated something the
        reviewer had already replaced.
        """
        previous = original.remake.voice if original.remake else None
        if previous is not None and previous.spoken_text:
            return previous.spoken_text, False

        transcript = self._transcript(original)
        if transcript is None:
            return "", True
        words = [
            word.text
            for segment in transcript.segments
            for word in (segment.words or [])
            if word.end_sec > cut.start_sec and word.start_sec < cut.end_sec
        ]
        return " ".join(w.strip() for w in words if w.strip()), True

    # ── The picture ──────────────────────────────────────────────────────────

    def _picture(
        self,
        context: StageContext,
        options: RemakeOptions,
        original: Clip,
        cut: _Cut,
        profile: RenderProfile,
        scratch: Path,
        voice: AppliedVoice | None,
        spoken_text: str,
    ) -> _Picture:
        """Produce the video, re-cutting from source only when it is needed.

        The cheap path is deliberately first and deliberately common: a
        voice-only remake leaves the picture exactly as it was reviewed, so
        there is nothing to render and the existing file is handed on.
        """
        # Two different asks, and only one of them needs a voice. REBUILD is a
        # consequence of new narration and cannot happen without it. REMOVE is a
        # change to the picture alone — "take the words off" — and requiring a
        # voice for it is what made `Remove caption` do nothing at all: the note
        # was read correctly, `_subtitles` would have honoured it, and this
        # predicate meant the re-cut that reaches `_subtitles` never ran.
        rebuilding_captions = (
            voice is not None
            and options.voice is not None
            and options.voice.captions is not VoiceCaptions.KEEP
        )
        removing_captions = _wanted_captions(options) is VoiceCaptions.REMOVE
        reframing = options.framing is not None
        retrimming = bool(options.start_delta_sec or options.end_delta_sec)
        # Hiding something is a change to the pixels, so it takes the expensive
        # path even when nothing else does. Regions remembered against the
        # source do NOT force it: the clip being corrected was rendered with
        # them already, so applying them again would cost a re-cut to change
        # nothing.
        hiding = options.obscure is not None and (
            options.obscure.auto or bool(options.obscure.regions)
        )

        if not (reframing or retrimming or rebuilding_captions or removing_captions or hiding):
            existing = Path(original.local_path)
            if not existing.is_file():
                raise RemakeStageError(
                    f"the clip's file is gone from this machine ({existing.name}), and this "
                    "remake does not re-cut from the source, so there is nothing to work from."
                )
            return _Picture(
                path=existing,
                keyframes=[],
                obscured=[],
                mode=inherited_mode(original),
                recut=False,
            )

        source = self._source_media(original)
        media = probe(source, ffprobe_bin=self._settings.ffprobe_bin)

        # **A remake that says nothing about framing must not change it.**
        # `framing=None` reaches `build_video_chain` as AS_RENDERED, which is
        # the profile's fixed centre crop — correct for a clip RENDER made, and
        # wrong for one that was already reframed. Before hiding existed this
        # was nearly unreachable, because a re-cut only happened when someone
        # asked for a different framing. Now "blur the logo" re-cuts too, and
        # without this a reviewer asking about a watermark gets back a FIT clip
        # silently cropped to its middle third.
        framing = options.framing if options.framing is not None else inherited_framing(original)

        obscure = self._hide(options, original, source, cut)
        keyframes = self._keyframes(framing, source, cut, media)
        subtitles = self._subtitles(
            options, original, cut, profile, scratch, voice, spoken_text, context
        )

        destination = scratch / "picture.mp4"
        try:
            graph = build_video_chain(
                media=media,
                profile=profile,
                framing=framing,
                keyframes=keyframes,
                subtitles_expr=_subtitles_filter(subtitles),
                obscure=obscure,
            )
        except FramingError as exc:
            raise RemakeStageError(str(exc)) from exc

        try:
            render_clip(
                RenderRequest(
                    source=source,
                    destination=destination,
                    start_sec=cut.start_sec,
                    end_sec=cut.end_sec,
                    profile=profile,
                    # Both already resolved into `video_filter` above: the
                    # framing and the caption burn have to compose into one
                    # graph, so they are built together rather than reassembled
                    # here from parts.
                    subtitles=None,
                    encoder=self._settings.video_encoder,
                    video_filter=graph,
                ),
                media,
                ffmpeg_bin=self._settings.ffmpeg_bin,
            )
        except RenderError as exc:
            raise RemakeStageError(f"the reframed clip would not render: {exc}") from exc

        return _Picture(
            path=destination,
            keyframes=keyframes,
            obscured=list(obscure.regions or []) if obscure is not None else [],
            mode=framing.mode if framing is not None else FramingMode.AS_RENDERED,
            recut=True,
        )

    # ── What to hide ─────────────────────────────────────────────────────────

    def _hide(
        self, options: RemakeOptions, original: Clip, source: Path, cut: _Cut
    ) -> ObscureOptions | None:
        """Every rectangle this render should cover, from all three places.

        Precedence is the argument, and `merge_regions` enforces it: a box the
        reviewer drew for this clip beats one remembered against the channel,
        which beats one detection found. They are the same kind of thing by the
        time they get here, which is what makes correcting a bad box an ordinary
        remake rather than a special case.

        Regions remembered against the source are applied on **every** re-cut,
        asked for or not. Without that, reframing a clip whose logo was hidden
        at RENDER would quietly bring the logo back, and the reviewer would have
        no way to connect the reappearance to the reframe they asked for.
        """
        request = options.obscure
        drawn = list(request.regions or []) if request is not None else []
        remembered = self._remembered(original)
        found: list[ObscureRegion] = []

        if request is not None and request.auto:
            try:
                detection = detect_static_regions(
                    source,
                    start_sec=cut.start_sec,
                    end_sec=cut.end_sec,
                    where=self._obscure_where,
                    avoid=[*drawn, *remembered],
                    ffmpeg_bin=self._settings.ffmpeg_bin,
                )
            except ObscureError as exc:
                # Not a failure of the remake. Everything else that was asked
                # for is still worth doing, and the reviewer can draw the box.
                log.warning("remake.obscure_failed", error=str(exc))
                self._note(f"the footage could not be searched for fixed marks: {exc}")
            else:
                found = detection.regions
                if not found and not drawn and not remembered:
                    self._refuse(
                        f"nothing fixed enough to hide was found — {detection.reason}. "
                        "Draw a box on the clip page and remake, and it goes exactly there."
                        if detection.reason
                        else "nothing fixed enough to hide was found in this clip. "
                        "Draw a box on the clip page and remake, and it goes exactly there."
                    )

        regions = merge_regions(drawn, remembered, found)
        if not regions:
            return None

        log.info(
            "remake.hiding",
            count=len(regions),
            drawn=len(drawn),
            remembered=len(remembered),
            found=len(found),
        )
        return ObscureOptions(
            auto=False,  # already resolved; the renderer never looks again
            regions=regions[:6],
            method=request.method if request is not None else None,
            strength=request.strength if request is not None else None,
        )

    def _remembered(self, original: Clip) -> list[ObscureRegion]:
        """What this channel always needs hidden, if anyone has said so."""
        if not original.source_id:
            return []
        source = self._sources.get(original.source_id)
        if source is None or source.obscure is None:
            return []
        return [
            region.model_copy(update={"found": ObscureFound.REMEMBERED})
            for region in source.obscure.regions or []
        ]

    def _keyframes(
        self, framing: Framing | None, source: Path, cut: _Cut, media: MediaInfo
    ) -> list[PanKeyframe]:
        """The window's path, from the reviewer or from the footage.

        Takes the *resolved* framing rather than the request, because a remake
        that inherited TRACK from its parent still has to track.
        """
        if framing is None or framing.mode is not FramingMode.TRACK:
            return resolve_keyframes(framing)

        try:
            result = plan_track(
                source,
                start_sec=cut.start_sec,
                end_sec=cut.end_sec,
                # The crop's width depends on the source's shape, and the
                # tracker has to score the window the render will actually use.
                source_aspect=(
                    media.width / media.height if media.width and media.height else 16 / 9
                ),
                smoothing_sec=float(framing.smoothing_sec or 2.0),
                max_pan_pct_per_sec=float(framing.max_pan_pct_per_sec or 12.0),
                zoom=float(framing.zoom or 1.0),
                ffmpeg_bin=self._settings.ffmpeg_bin,
            )
        except TrackError as exc:
            raise RemakeStageError(f"the footage could not be analysed: {exc}") from exc

        if not result.is_confident:
            # Still rendered, not refused. A tracked crop over footage with
            # little movement is a centred crop, which is exactly what the clip
            # already had — so the honest outcome is a clip plus a record of how
            # little the tracker found, rather than a failure the reviewer
            # cannot act on.
            log.info(
                "remake.track_unconfident",
                coverage=round(result.coverage, 2),
                samples=result.samples,
            )
        return resolve_keyframes(framing, tracked=result.keyframes)

    def _subtitles(
        self,
        options: RemakeOptions,
        original: Clip,
        cut: _Cut,
        profile: RenderProfile,
        scratch: Path,
        voice: AppliedVoice | None,
        spoken_text: str,
        context: StageContext,
    ) -> Path | None:
        """The caption file for the re-rendered picture, if it has captions.

        Three cases, and the interesting one is the third:

        * No new voice — captions come from the source's transcript, as RENDER
          would have built them.
        * REMOVE — no captions at all.
        * REBUILD — the narration is transcribed *back*, so the captions match
          what the synthesiser actually said. A synthesiser does not read a
          sentence at the speed the script implies, and captions cut from the
          script drift within a few seconds.
        """
        wanted = _wanted_captions(options)

        if wanted is VoiceCaptions.REMOVE:
            return None
        if voice is None or wanted is VoiceCaptions.KEEP:
            transcript = self._transcript(original)
            return self._write_ass(transcript, cut, profile, scratch, rebased=True)

        # REBUILD.
        narration = scratch / "narration.wav"
        if not narration.is_file():
            log.warning("remake.no_narration_to_align", clip=original.id)
            return None

        aligned = self._align(context, narration, spoken_text)
        if aligned is None:
            return None
        return self._write_ass(
            aligned, _Cut(0.0, cut.duration_sec), profile, scratch, rebased=False
        )

    def _align(self, context: StageContext, narration: Path, spoken_text: str) -> Transcript | None:
        """Recover word timings from the narration we just generated.

        Reuses the existing Whisper loader rather than adding an aligner: the
        model is already here, already brokered, and transcribing thirty seconds
        of clean synthetic speech is a few seconds of work with none of the
        accuracy problems that make forced alignment its own dependency.
        """
        transcriber = self._build_transcriber(context)
        if transcriber is None:
            # REBUILD quietly becomes REMOVE here, and saying so matters: the
            # reviewer asked for captions and is about to get a clip without any.
            # Cutting them from the script instead would be worse — a synthesiser
            # does not read a sentence at the speed the script implies, so those
            # drift within seconds and read as a bug rather than an omission.
            log.warning(
                "remake.captions_not_rebuilt",
                reason="this worker has no transcriber (the gpu extra is not installed)",
                effect="the clip is rendered without captions",
            )
            self._note("captions could not be rebuilt: this worker has no transcriber")
            return None
        try:
            result = transcriber.transcribe(narration, source_id="remake-narration")
        except Exception as exc:  # noqa: BLE001 - alignment is best-effort
            log.warning(
                "remake.captions_not_rebuilt",
                reason=f"aligning the narration failed: {exc}",
                effect="the clip is rendered without captions",
                spoken_chars=len(spoken_text),
            )
            self._note(f"captions could not be rebuilt: {exc}")
            return None
        return result.transcript

    def _write_ass(
        self,
        transcript: Transcript | None,
        cut: _Cut,
        profile: RenderProfile,
        scratch: Path,
        *,
        rebased: bool,
    ) -> Path | None:
        if transcript is None:
            return None
        words = [word for segment in transcript.segments for word in (segment.words or [])]
        cues = group_into_cues(
            words,
            style=profile.captions,
            clip_start_sec=cut.start_sec if rebased else 0.0,
            clip_end_sec=cut.end_sec if rebased else cut.duration_sec,
        )
        if not cues:
            return None
        path = scratch / "captions.ass"
        path.write_text(build_ass(cues, style=profile.captions), encoding="utf-8", newline="\n")
        return path

    # ── The mix ──────────────────────────────────────────────────────────────

    def _mix(
        self,
        options: VoiceOptions | None,
        picture: Path,
        voice: AppliedVoice | None,
        original: Clip,
        cut: _Cut,
        scratch: Path,
    ) -> tuple[Path, SpeechMode | None]:
        """Put the narration onto the picture, or hand the picture straight on.

        Returns the mode the mix ACTUALLY ran in, or None when no narration ran.
        `_score` turns on it, and the requested mode would be the wrong thing to
        ask: a BED over a picture with no audio is downgraded to REPLACE here,
        and that downgrade takes the clip's music with it.
        """
        if voice is None or options is None:
            return picture, None

        narration = scratch / "narration.wav"
        media = probe(picture, ffprobe_bin=self._settings.ffprobe_bin)
        # The picture's OWN length, not the window that was planned. On the
        # cheap path the picture is the existing clip file, which may be longer
        # than the computed window — and `-t` would then cut the copied video
        # stream, throwing away footage nobody asked to lose.
        picture_sec = media.duration_sec or cut.duration_sec
        plan = plan_narration(
            mode=options.mode,
            clip_duration_sec=picture_sec,
            speech_duration_sec=float(voice.speech_duration_sec or 0.0),
            gain_db=options.gain_db,
            duck_db=options.duck_db,
            has_original_audio=media.has_audio,
        )
        if not plan.fits:
            # Recorded rather than corrected: the picture is never retimed to
            # fit the audio. See clipforge.media.narration.
            log.warning(
                "remake.narration_overruns",
                by_sec=round(plan.overruns_by_sec, 2),
                clip_sec=round(picture_sec, 2),
            )

        destination = scratch / "mixed.mp4"
        argv = build_narration_args(
            plan,
            clip_path=str(picture),
            speech_path=str(narration),
            output_path=str(destination),
            # The picture is already encoded — either by this stage's reframe or
            # by the RENDER that produced the original — so copying is both
            # correct and free.
            reencode_video=False,
            ffmpeg=self._settings.ffmpeg_bin,
        )
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv, no shell
                argv, capture_output=True, text=True, timeout=_MIX_TIMEOUT_S, check=False
            )
        except subprocess.TimeoutExpired as exc:
            # A TimeoutError rather than RemakeStageError, for the reason given
            # at the same raise in stages/music.py: everything else this stage
            # raises is a property of the request, and the runner gives those up
            # immediately. A hung ffmpeg is the one thing here a retry fixes.
            raise TimeoutError(f"mixing the narration timed out after {_MIX_TIMEOUT_S}s") from exc
        if done.returncode != 0:
            raise RemakeStageError(f"the narration would not mix: {done.stderr.strip()[:400]}")
        if original.duration_sec and plan.mode is SpeechMode.BED and not media.has_audio:
            log.info("remake.bed_without_audio", clip=original.id)
        return destination, plan.mode

    # ── The soundtrack ───────────────────────────────────────────────────────

    def _score(
        self,
        context: StageContext,
        *,
        options: RemakeOptions,
        original: Clip,
        final: Path,
        recut: bool,
        spoke: SpeechMode | None,
        scratch: Path,
    ) -> tuple[Path, AppliedMusic | None]:
        """Put the clip's approved soundtrack back onto the corrected picture.

        Carried by default, because a reviewer correcting the framing of a
        scored clip is not asking about the music — and before this they got
        back a clip with the source video's own commentary on it, or no audio at
        all, still recorded as having a soundtrack.

        **After the narration, never before.** `MusicMode.REPLACE` and
        `SpeechMode.REPLACE` both drop `[0:a]` from their graphs, so scoring
        first has the music thrown away the moment the reviewer asks for a
        replaced voice — which is what the clip page sends by default. This way
        round is what both modules were written for: the bed's sidechain key
        becomes the finished narration, and the music ducks under the new voice.

        **Never fails the remake.** The picture correction is what was asked for
        and is already encoded by the time this runs. A track that will not
        fetch costs a refusal and `music=None`, which is a clip that says what
        it is — the alternative is one claiming a soundtrack it does not
        contain, and that is the bug this whole pass exists to end.
        """
        applied = original.music
        if applied is None:
            return final, None

        # The one branch where the soundtrack is provably still in the file: the
        # picture is the reviewed file handed straight on, and the audio was
        # either untouched or rebuilt as a BED, which keeps `[0:a]` — and
        # `[0:a]` is where the music lives. Mixing it again here would put two
        # copies of the track on the clip.
        intact = not recut and spoke in (None, SpeechMode.BED)

        if options.keep_music is False:
            if intact:
                # **Refused, not recorded.** The track is mixed into `[0:a]` and
                # a mix cannot be un-mixed; this branch copied the reviewed
                # picture rather than re-encoding it, so there is no pass for
                # the music to be left out of. Writing `music=None` over that
                # was worse than merely inaccurate: the clip page gates the
                # Add-a-track panel on `music` being null, so the null re-opened
                # the door to mixing a SECOND track over the first — the exact
                # doubling this whole pass exists to prevent. A record that
                # matches the file is the only option with no lie in it.
                self._refuse(
                    "the soundtrack could not be dropped: this remake copied the reviewed "
                    "picture instead of re-cutting it, and a track is mixed into the audio "
                    "rather than kept beside it. Ask for a trim or a reframe as well and it "
                    "goes."
                )
                return final, applied
            self._note("the soundtrack was dropped, as asked")
            return final, None

        if intact:
            return final, applied

        try:
            # The file the mix will actually read. Not `cut.duration_sec` and
            # not `original.duration_sec`: `-t` bounds the copied video stream
            # as well as the looping music, and a plan built from a 12-second
            # window against a 20.000-second picture produced a 12.000-second
            # file with the rest of the footage simply gone.
            media = probe(final, ffprobe_bin=self._settings.ffprobe_bin)
            moved = abs(media.duration_sec - float(original.duration_sec or 0.0)) > 0.05

            mode = applied.mode
            if mode is MusicMode.REPLACE and spoke is not None:
                # REPLACE drops `[0:a]`, and `[0:a]` is now the narration this
                # job was asked to produce. Carried verbatim it would throw away
                # the voice to make room for the music.
                mode = MusicMode.BED

            result = apply_music(
                picture=final,
                destination=scratch / "scored.mp4",
                duration_sec=media.duration_sec,
                source=applied.source,
                mode=mode,
                gain_db=applied.gain_db,
                # Null on a clip scored before this was recorded, which is not
                # the same as false: the MusicOptions default is true.
                align_to_beat=applied.align_to_beat is not False,
                # The excerpt the reviewer approved, reused verbatim whenever
                # the picture is still the same length — `pick_section` reads
                # the energy envelope over a window of the clip's length, so a
                # ten-second change moves what it chooses by about nine seconds
                # of track. Identical, not merely similar, is the point.
                forced_start_sec=None if moved else applied.music_start_sec,
                forced_tempo_bpm=None if moved else applied.tempo_bpm,
                has_original_audio=media.has_audio,
                # The same directory MUSIC fetched into, so a track already on
                # this machine is not pulled off YouTube a second time.
                work_dir=self._workspace.music_dir,
                ffmpeg=self._settings.ffmpeg_bin,
                ffprobe=self._settings.ffprobe_bin,
                on_progress=context.progress,
            )
        except Exception as exc:  # noqa: BLE001 - the remake must never fail over the music
            # Everything the seam can raise, and none of it is worth a finished
            # clip: ScoringError, TimeoutError, IngestError from a track that
            # will not fetch, ToolchainError, ProbeError, and a bare RuntimeError
            # from a track with no audio in it.
            log.warning("remake.music_not_carried", clip=original.id, error=str(exc))
            # The instruction first and the error last, because `_refuse` cuts
            # at 300 and a yt-dlp failure is a paragraph. What the reviewer does
            # next must survive the truncation; the whole message is in the log.
            self._refuse(
                "the soundtrack could not be put back, so this clip has no music — "
                "everything else you asked for was done. Add the track again with Add "
                f"music. The mix said: {exc}"
            )
            return final, None

        if mode is not applied.mode:
            self._note(
                "this clip's music replaced its audio and this remake adds a narration, so "
                "the track was put underneath the voice instead of over it"
            )
        if moved:
            self._note(
                "the clip's length changed, so the music was fitted again and starts from a "
                "different point in the track than the version you approved"
            )
        log.info(
            "remake.music_carried",
            clip=original.id,
            mode=result.plan.mode.value,
            recorded_mode=applied.mode.value,
            reused_excerpt=not moved,
            music_start_sec=result.plan.music_start_sec,
        )
        return result.path, AppliedMusic(
            # From the plan that ran, never from what was asked for: a BED over
            # a picture with no audio comes back as a REPLACE.
            mode=result.plan.mode,
            captions=applied.captions,
            source=applied.source,
            track_title=result.track_title or applied.track_title,
            tempo_bpm=result.plan.tempo_bpm,
            music_start_sec=result.plan.music_start_sec,
            # The reviewer's own inputs, carried on unchanged so the next remake
            # reproduces this mix rather than the stage's defaults.
            gain_db=applied.gain_db,
            align_to_beat=applied.align_to_beat,
        )

    # ── Saving ───────────────────────────────────────────────────────────────

    def _publish(
        self,
        context: StageContext,
        *,
        clip_id: str,
        original: Clip,
        final: Path,
        profile: RenderProfile,
        options: RemakeOptions,
        interpretation: NoteInterpretation | None,
        keyframes: list[PanKeyframe],
        obscured: list[ObscureRegion],
        framing_mode: FramingMode,
        voice: AppliedVoice | None,
        music: AppliedMusic | None,
        cut: _Cut,
        scratch: Path,
        metadata: ClipMetadata | None = None,
        part: Part | None = None,
    ) -> StageOutcome:
        media = probe(final, ffprobe_bin=self._settings.ffprobe_bin)
        ref = self._blobs.put(
            f"clips/{context.job.uid}/{clip_id}.mp4", final, content_type="video/mp4"
        )

        try:
            images = extract_poster(
                final,
                duration_sec=media.duration_sec,
                work_dir=scratch,
                ffmpeg_bin=self._settings.ffmpeg_bin,
            )
        except PosterError as exc:
            # A missing poster costs a thumbnail in the review queue, not a
            # clip. Failing the whole remake over it would throw away the render
            # that just succeeded.
            log.warning("remake.poster_failed", error=str(exc))
            images = None

        now = datetime.now(UTC)
        mode = framing_mode
        remade = Clip(
            id=clip_id,
            uid=context.job.uid,
            candidate_id=original.candidate_id,
            source_id=original.source_id,
            job_id=context.job.id,
            derived_from_clip_id=original.id,
            # A remade music video is still that song's video, and its music is
            # still AI-generated: dropping this lost both the link back to the
            # track and the synthetic-media declaration at publish.
            track_id=original.track_id,
            # One lineage, however many corrections. `lineageId` is inherited
            # rather than recomputed, so the chain stays flat: a remake of a
            # remake of a remake all point at the clip RENDER made, and the
            # review queue can group on one equality rather than walking a list.
            # A part of a split is the exception: it is a different clip, not a
            # version of this one, so it starts a lineage of its own. See
            # `_publish_parts`.
            lineage_id=clip_id if part is not None else (original.lineage_id or original.id),
            version=1 if part is not None else (original.version or 1) + 1,
            location=(
                ClipLocation.REMOTE
                if (ref.storage_path or ref.playback_url)
                else ClipLocation.LOCAL
            ),
            local_path=str(ref.local_path),
            playback_url=ref.playback_url,
            storage_path=ref.storage_path,
            playback_expires_at=ref.expires_at,
            duration_sec=round(media.duration_sec, 3),
            width_px=media.width,
            height_px=media.height,
            size_bytes=ref.size_bytes,
            render_profile=profile.identifier,
            # Rewritten when the language moved, inherited otherwise. A remake
            # that only reframed should not quietly acquire a new name — the
            # reviewer is comparing it against the version it came from.
            title=_titled(metadata.title if metadata else original.title, part),
            description=metadata.description if metadata else original.description,
            tags=list(metadata.tags) if metadata else list(original.tags or []),
            # PENDING, always. The clip that was approved is the one this was
            # made from; a correction is a different edit and deserves to be
            # watched before it goes anywhere.
            review=ReviewState.PENDING,
            # What `_score` actually produced, which is the only honest source
            # for it. `original.music` was what stood here, and on every path
            # that rebuilds the audio it described a soundtrack the file had
            # just lost.
            music=music,
            remake=AppliedRemake(
                notes=options.notes,
                interpretation=interpretation,
                framing_mode=mode,
                keyframes=keyframes,
                obscured=obscured[:6],
                voice=voice,
                refusals=self._refusals[:8],
                warnings=self._notes[:8],
                start_sec=round(cut.start_sec, 3),
                end_sec=round(cut.end_sec, 3),
                split=(
                    AppliedSplit(
                        index=part.index,
                        count=part.count,
                        start_sec=round(part.start_sec, 3),
                        end_sec=round(part.end_sec, 3),
                    )
                    if part is not None
                    else None
                ),
            ),
            created_at=now,
        )

        # Same guard as RENDER: a poster whose dimensions could not be read
        # fails ClipPreview validation, and losing a finished remake over a
        # thumbnail is the wrong trade. See clipforge.media.poster._dimensions.
        if images is not None and not (images.width_px > 0 and images.height_px > 0):
            log.warning("remake.preview_unusable", clip_id=clip_id, detail="no poster saved")
            images = None

        preview = (
            ClipPreview(
                clip_id=clip_id,
                poster_base64=images.poster_base64,
                filmstrip_base64=images.filmstrip_base64,
                width_px=images.width_px,
                height_px=images.height_px,
                byte_size=images.byte_size,
                created_at=now,
            )
            if images is not None
            else None
        )
        self._clips.save(remade, preview=preview)

        detail = _describe(mode, voice, keyframes, obscured)
        if self._notes:
            detail = f"{detail} ({'; '.join(self._notes)})"
        log.info(
            "remake.done",
            clip_id=clip_id,
            derived_from=original.id,
            framing=mode.value,
            keyframes=len(keyframes),
            voice=voice.voice if voice else None,
            size_mb=round(ref.size_bytes / 1_048_576, 2),
        )
        return StageOutcome(detail=detail, metadata={"clipId": clip_id})

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _source_media(self, original: Clip) -> Path:
        source = self._sources.get(original.source_id) if original.source_id else None
        if source is None or not source.local_path or not Path(source.local_path).is_file():
            raise RemakeStageError(
                "changing the framing means re-cutting from the original video, and it is "
                "no longer on this machine — the workspace collector reclaims sources. "
                "Re-ingest the source and try again, or remake only the voice, which "
                "works on the rendered clip and does not need it."
            )
        return Path(source.local_path)

    def _transcript(self, original: Clip) -> Transcript | None:
        source = self._sources.get(original.source_id) if original.source_id else None
        if source is None or not source.content_hash:
            return None
        return self._archive.load(
            source.content_hash,
            model_version(self._settings.whisper_model, self._settings.whisper_compute_type),
        )

    def _build_transcriber(self, context: StageContext) -> Aligner | None:
        """Whisper, holding the worker's own broker lease.

        Built per use from `context.broker` rather than injected at
        construction, for the same reason TranscribeStage does it: the broker is
        the single authority on what is resident in 6 GB of VRAM, and a stage
        that brought its own would be a second authority that could disagree
        with the first.
        """
        if self._transcriber is not None:
            return self._transcriber
        try:
            from clipforge.models.whisper import WhisperTranscriber
        except ImportError:
            # No GPU extra on this worker. Reframing still works; rebuilt
            # captions do not, and the caller keeps the script's own timings.
            return None
        settings = context.settings
        return WhisperTranscriber(
            model=settings.whisper_model,
            compute_type=settings.whisper_compute_type,
            device=settings.whisper_device,
            broker=context.broker,
        )

    def _ollama(self) -> OllamaClient | None:
        if self._client_factory is not None:
            return self._client_factory()
        return OllamaClient(
            host=self._settings.ollama_host,
            model=self._settings.ollama_model,
            num_ctx=self._settings.ollama_num_ctx,
        )


def _titled(title: str | None, part: Part | None) -> str | None:
    """The title, with the part's place in the whole when it is one of several."""
    return part_title(title, part) if part is not None else title


def _wanted_captions(options: RemakeOptions) -> VoiceCaptions | None:
    """What this remake wants done with the burned-in captions.

    Two places can say it, and they are not competing. `voice.captions` comes
    with a new narration and is the only one that can mean REBUILD; the
    top-level `captions` is for a reviewer who wants the words off the picture
    and is not touching the soundtrack. The voice wins when both are set,
    because a note that changed the language has already decided what the
    captions must say.
    """
    if options.voice is not None:
        return options.voice.captions
    return options.captions


def _inherited_voice(original: Clip) -> VoiceOptions | None:
    """The narration a re-cut has to put back, when the clip had one.

    Reproduced from `AppliedVoice.spokenText` rather than re-derived: those are
    the exact words a synthesiser was handed last time, so passing them as a
    script means no transcript, no translation and no second opinion from a
    model that might read the sentence differently today. The same voice at the
    same language yields the same narration.

    A clip old enough to have no `spokenText` falls back to re-deriving it,
    which is a worse answer than reproduction and a much better one than
    silence.
    """
    applied = original.remake.voice if original.remake is not None else None
    if applied is None:
        return None
    spoken = (applied.spoken_text or "").strip()
    return VoiceOptions(
        mode=applied.mode,
        voice=applied.voice,
        language=applied.language,
        script=spoken or None,
        # Nothing to translate when the words are already the finished ones.
        translate=bool(applied.translated) if not spoken else False,
        # The picture is being rebuilt, so burnt-in captions have to be too or
        # they show words against the wrong frames.
        captions=VoiceCaptions.REBUILD,
    )


def _prefill(
    options: RemakeOptions, accepted: list[Preference]
) -> tuple[RemakeOptions, list[Preference]]:
    """Fill in what the reviewer left open, from what they have already taught.

    A preference is a default, and a default that overrides a choice is not a
    default — so this only touches settings this request said nothing about.
    The reviewer's silence is the opening; their note and their form both close
    it.

    Returns the preferences that actually changed something, so the ones that
    never fire can be told apart from the ones carrying the work.
    """
    if not accepted:
        return options, []

    framing_set = options.framing is not None
    voice_set = options.voice is not None
    defaults = apply_to_options(accepted, framing_set=framing_set, voice_set=voice_set)
    if defaults.framing_mode is None and not defaults.language:
        return options, []

    updated = options.model_copy(deep=True)
    used: list[Preference] = []
    if defaults.framing_mode is not None and not framing_set:
        updated.framing = Framing(mode=defaults.framing_mode)
        used.extend(p for p in accepted if p.defaults and p.defaults.framing_mode is not None)
    if defaults.language and not voice_set:
        updated.voice = VoiceOptions(
            mode=SpeechMode.REPLACE,
            voice=DEFAULT_VOICES.get(kokoro_language(defaults.language), "af_heart"),
            language=defaults.language,
            translate=True,
            captions=VoiceCaptions.REBUILD,
        )
        used.extend(p for p in accepted if p.defaults and p.defaults.language)
    return updated, used


def _subtitles_filter(path: Path | None) -> str | None:
    if path is None:
        return None
    text = str(path.resolve()).replace("\\", "/").replace(":", "\\:")
    return f"subtitles='{text}'"


def _describe(
    mode: FramingMode,
    voice: AppliedVoice | None,
    keyframes: list[PanKeyframe],
    obscured: list[ObscureRegion] = [],  # noqa: B006 - read, never mutated
) -> str:
    parts: list[str] = []
    if mode is FramingMode.TRACK:
        parts.append(f"tracked across {len(keyframes)} points")
    elif mode is FramingMode.PAN:
        parts.append(f"panned across {len(keyframes)} points")
    elif mode is FramingMode.FIT:
        parts.append("whole frame fitted")
    if voice is not None:
        spoken = f"{voice.voice} in {voice.language}"
        parts.append(f"re-voiced ({spoken}{', translated' if voice.translated else ''})")
    if obscured:
        where = ", ".join(describe_region(region) for region in obscured[:3])
        parts.append(f"hid {len(obscured)} fixed mark{'s' if len(obscured) > 1 else ''}: {where}")
    return ", ".join(parts) if parts else "re-cut"
