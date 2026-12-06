import type { Clip, Job, Publication, Track } from '@clipforge/contracts';

import { publishStateOf, type PublishStateKind } from '../../core/publish-state';

/**
 * What became of a track once it was kept: its videos, and how far each one
 * has got — drawn, reviewed, published.
 *
 * Nothing on the track records this. A MUSIC_VIDEO job makes clips that carry
 * the track's id, and from there each clip goes through Review and Publish like
 * any other, so the answer is read back from those: the clips, the job still
 * drawing, and each approved clip's publish attempts. Reading it rather than
 * keeping a list on the track means a video rejected and tidied away stops
 * counting without anyone updating anything.
 */

/** Where one video has got to, from drawn to on the channel. */
export type VideoStage = 'REVIEW' | 'REJECTED' | PublishStateKind;

export type VideoShape = 'FULL' | 'SHORT';

export interface TrackVideo {
  readonly clip: Clip;
  readonly shape: VideoShape;
  readonly stage: VideoStage;
  readonly label: string;
  /** The platform's page for it, once it is published. */
  readonly url: string | null;
  /** When it went out, or is due to. */
  readonly at: string | null;
}

export interface TrackVideos {
  /** The newest version of each video, full ones first. */
  readonly videos: readonly TrackVideo[];
  /** A MUSIC_VIDEO job still drawing, if there is one. */
  readonly making: Job | null;
  /** The last attempt, when it failed and nothing has been made since. */
  readonly failed: Job | null;
}

export const NO_VIDEOS: TrackVideos = { videos: [], making: null, failed: null };

/** Which tracks the list shows, by whether they have a video yet. */
export type VideoFilter = 'ANY' | 'WITHOUT' | 'WITH';

export const VIDEO_FILTERS: readonly { readonly filter: VideoFilter; readonly label: string }[] = [
  { filter: 'ANY', label: 'Any' },
  { filter: 'WITHOUT', label: 'No video yet' },
  { filter: 'WITH', label: 'Has a video' },
];

/** The prefix a music video's candidateId carries, which every remake inherits. */
const CANDIDATE_PREFIX = 'track-';

/**
 * The track a clip is a video of, or null.
 *
 * `trackId` first. A remake used to drop it but keeps `candidateId`, which the
 * worker writes as `track-{id}`, so that is the fallback: without it a remade
 * video would fall off its song.
 */
export function trackIdOf(clip: Clip): string | null {
  if (clip.trackId) return clip.trackId;
  return clip.candidateId.startsWith(CANDIDATE_PREFIX)
    ? clip.candidateId.slice(CANDIDATE_PREFIX.length) || null
    : null;
}

/** A Short is the tall one; the render profile says so, and so does its shape. */
export function shapeOf(clip: Clip): VideoShape {
  if (clip.renderProfile?.includes('short')) return 'SHORT';
  if (clip.widthPx && clip.heightPx) return clip.heightPx > clip.widthPx ? 'SHORT' : 'FULL';
  return 'FULL';
}

/**
 * The newest version of each video.
 *
 * A remake is a new clip in the same lineage; the reviewer decides about the
 * latest, and a version superseded by an approved one is already decided.
 */
export function latestVersions(clips: readonly Clip[]): Clip[] {
  const best = new Map<string, Clip>();
  for (const clip of clips) {
    if (clip.supersededAt) continue;
    const key = clip.lineageId ?? clip.id;
    const held = best.get(key);
    if (!held || (clip.version ?? 1) > (held.version ?? 1)) best.set(key, clip);
  }
  return [...best.values()];
}

/** Where one clip has got to. Publish attempts matter only once it is approved. */
export function videoOf(
  clip: Clip,
  publications: readonly Publication[],
  publishJobs: readonly Job[],
  now: Date,
): TrackVideo {
  const shape = shapeOf(clip);
  if (clip.review === 'PENDING') {
    return { clip, shape, stage: 'REVIEW', label: 'In review', url: null, at: null };
  }
  if (clip.review === 'REJECTED') {
    return {
      clip,
      shape,
      stage: 'REJECTED',
      label: 'Rejected',
      url: null,
      at: clip.reviewedAt ?? null,
    };
  }
  const state = publishStateOf(
    publications,
    publishJobs.filter((job) => job.clipId === clip.id),
    now,
  );
  return {
    clip,
    shape,
    stage: state.kind,
    label: state.kind === 'READY' ? 'Approved, not published' : state.label,
    url: state.kind === 'PUBLISHED' ? (state.publication?.externalUrl ?? null) : null,
    at: state.at,
  };
}

/**
 * Every track's videos, by track id.
 *
 * `musicJobs` are MUSIC_VIDEO jobs; a running or queued one is "being drawn",
 * and a failed one is worth saying only when nothing newer has been made from
 * the same track — an old failure under a published video is noise.
 */
export function videosByTrack(
  clips: readonly Clip[],
  musicJobs: readonly Job[],
  publications: ReadonlyMap<string, readonly Publication[]>,
  publishJobs: readonly Job[],
  now: Date = new Date(),
): Map<string, TrackVideos> {
  const clipsOf = new Map<string, Clip[]>();
  for (const clip of clips) {
    const trackId = trackIdOf(clip);
    if (!trackId) continue;
    clipsOf.set(trackId, [...(clipsOf.get(trackId) ?? []), clip]);
  }

  const jobsOf = new Map<string, Job[]>();
  for (const job of musicJobs) {
    const trackId = job.musicVideoOptions?.trackId;
    if (!trackId) continue;
    jobsOf.set(trackId, [...(jobsOf.get(trackId) ?? []), job]);
  }

  const result = new Map<string, TrackVideos>();
  for (const trackId of new Set([...clipsOf.keys(), ...jobsOf.keys()])) {
    const all = clipsOf.get(trackId) ?? [];
    const videos = latestVersions(all)
      .map((clip) => videoOf(clip, publications.get(clip.id) ?? [], publishJobs, now))
      .sort(
        (a, b) =>
          (a.shape === b.shape ? 0 : a.shape === 'FULL' ? -1 : 1) ||
          (a.clip.createdAt < b.clip.createdAt ? 1 : -1),
      );
    const jobs = jobsOf.get(trackId) ?? [];
    const making =
      newest(jobs.filter((job) => job.status === 'QUEUED' || job.status === 'RUNNING')) ?? null;
    const lastFailure = newest(jobs.filter((job) => job.status === 'FAILED'));
    const newestClip = newest(all);
    const failed =
      lastFailure && (!newestClip || newestClip.createdAt < lastFailure.createdAt)
        ? lastFailure
        : null;
    result.set(trackId, { videos, making, failed });
  }
  return result;
}

/**
 * Whether a track counts as "has a video": one being drawn, or one that was not
 * turned down. A rejected video does not count — that song still needs one.
 */
export function hasVideo(videos: TrackVideos | undefined): boolean {
  if (!videos) return false;
  return videos.making !== null || videos.videos.some((video) => video.stage !== 'REJECTED');
}

export function filterByVideo<T extends Track>(
  tracks: readonly T[],
  filter: VideoFilter,
  videos: ReadonlyMap<string, TrackVideos>,
): T[] {
  if (filter === 'ANY') return [...tracks];
  const wanted = filter === 'WITH';
  return tracks.filter((track) => hasVideo(videos.get(track.id)) === wanted);
}

/** Furthest along first: this is the order the summary chip picks from. */
const PROGRESS: readonly VideoStage[] = [
  'PUBLISHED',
  'UPLOADING',
  'SCHEDULED',
  'QUEUED',
  'READY',
  'FAILED',
  'REVIEW',
  'REJECTED',
];

/** One chip for the track's header: how far its furthest video has got. */
export interface VideoSummary {
  readonly label: string;
  readonly tone: 'none' | 'busy' | 'review' | 'ready' | 'done' | 'bad';
}

export function summarise(videos: TrackVideos | undefined): VideoSummary {
  const all = videos?.videos ?? [];
  const live = all.filter((video) => video.stage !== 'REJECTED');
  const published = live.filter((video) => video.stage === 'PUBLISHED').length;
  if (published > 0) {
    return {
      label: published === live.length ? 'Published' : `${published} of ${live.length} published`,
      tone: 'done',
    };
  }
  if (videos?.making) return { label: 'Video being made', tone: 'busy' };
  const furthest = PROGRESS.find((stage) => all.some((video) => video.stage === stage));
  switch (furthest) {
    case 'UPLOADING':
      return { label: 'Uploading', tone: 'busy' };
    case 'SCHEDULED':
      return { label: 'Scheduled', tone: 'busy' };
    case 'QUEUED':
      return { label: 'Publish queued', tone: 'busy' };
    case 'READY':
      return { label: 'Ready to publish', tone: 'ready' };
    case 'FAILED':
      return { label: 'Publish failed', tone: 'bad' };
    case 'REVIEW':
      return { label: 'Video in review', tone: 'review' };
    case 'REJECTED':
      return { label: 'Video rejected', tone: 'bad' };
    default:
      return videos?.failed
        ? { label: 'Video failed', tone: 'bad' }
        : { label: 'No video yet', tone: 'none' };
  }
}

/**
 * What the Make video chooser starts with: whatever the track does not have
 * yet, and the Short as last chosen when it has neither.
 */
export function defaultShapes(
  videos: TrackVideos | undefined,
  shortByDefault: boolean,
): { full: boolean; short: boolean } {
  const live = (videos?.videos ?? []).filter((video) => video.stage !== 'REJECTED');
  const hasFull = live.some((video) => video.shape === 'FULL');
  const hasShort = live.some((video) => video.shape === 'SHORT');
  if (hasFull && hasShort) return { full: true, short: shortByDefault };
  if (hasFull) return { full: false, short: true };
  return { full: true, short: hasShort ? false : shortByDefault };
}

function newest<T extends { createdAt: string }>(items: readonly T[]): T | null {
  let best: T | null = null;
  for (const item of items) if (!best || item.createdAt > best.createdAt) best = item;
  return best;
}
