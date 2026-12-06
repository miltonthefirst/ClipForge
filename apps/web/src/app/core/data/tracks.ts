import { Injectable, inject } from '@angular/core';
import type {
  Clip,
  GenerateMusicOptions,
  Job,
  MusicVideoOptions,
  Track,
  TrackStatus,
  Trend,
} from '@clipforge/contracts';

import { FirestoreGateway, type Live } from '../firestore/gateway';
import type { QuerySpec } from '../firestore/spec';

/**
 * Generated music, at `tracks/{id}` (docs/MUSIC-PLAN.md).
 *
 * The worker writes a track when it imports what the generator made; a person
 * listens and keeps it or not. That verdict is the only thing the rules let a
 * client write here, and it is what decides which tracks may go under a clip or
 * out as a video of their own.
 */

/** Enough for a library at this project's volume; newest first. */
export const TRACK_PAGE = 100;

export const TRACKS_QUERY: QuerySpec = {
  collection: 'tracks',
  orderBy: [['createdAt', 'desc']],
  limit: TRACK_PAGE,
};

/**
 * The latest trends, for a song about one. One `orderBy` and a bound: no
 * composite index. Thirty is the most one research run writes.
 */
export const RECENT_TRENDS_QUERY: QuerySpec = {
  collection: 'trends',
  orderBy: [['createdAt', 'desc']],
  limit: 30,
};

/**
 * Every music video, whichever version. A MUSIC_VIDEO clip's candidateId is
 * `track-{trackId}` and every remake inherits it, so one range on that field
 * finds them all — a single-field index, no composite. Bounded: a couple of
 * videos per kept track, with room for their remakes.
 */
export const MUSIC_VIDEO_CLIPS_QUERY: QuerySpec = {
  collection: 'clips',
  where: [
    ['candidateId', '>=', 'track-'],
    // '.' sorts straight after '-', so this is "starts with track-".
    ['candidateId', '<', 'track.'],
  ],
  limit: 300,
};

/**
 * The music video jobs that still say something: drawing now, waiting, or
 * failed. Two equality filters, which Firestore serves without a composite
 * index; COMPLETED ones are left out because their clips say the rest.
 */
export const MUSIC_VIDEO_JOBS_QUERY: QuerySpec = {
  collection: 'jobs',
  where: [
    ['type', '==', 'MUSIC_VIDEO'],
    ['status', 'in', ['QUEUED', 'RUNNING', 'FAILED']],
  ],
  limit: 100,
};

/** Which videos one Make video press asks for. At least one of the two. */
export interface VideoShapes {
  readonly full: boolean;
  readonly short: boolean;
}

/** A sound to start from. Words only: never an artist (docs/MUSIC-PLAN.md). */
export interface SongStyle {
  readonly name: string;
  readonly style: string;
}

export const SONG_STYLES: readonly SongStyle[] = [
  { name: 'Amapiano', style: 'amapiano, deep log drum bass, shakers, warm piano chords, soulful' },
  {
    name: 'Afrobeats',
    style: 'afrobeats, bouncy percussion, bright guitar licks, warm bass, sunny',
  },
  { name: 'Pop', style: 'upbeat pop, catchy hook, bright synths, punchy drums' },
  { name: 'Hip-hop', style: 'boom bap hip hop, deep bass, crisp snare, jazzy chords' },
  { name: 'Gospel', style: 'uplifting gospel, choir backing vocals, organ, handclaps, soulful' },
  { name: 'Acoustic', style: 'acoustic guitar ballad, warm and intimate, light percussion' },
  { name: 'Lo-fi', style: 'lo-fi hip hop, mellow Rhodes piano, vinyl crackle, laid-back drums' },
  { name: 'Cinematic', style: 'cinematic, strings and piano, building, big drums' },
];

/**
 * The song job a client is allowed to write. Mirrors `GENERATE_MUSIC_PIPELINE`:
 * LYRICS then SING, both on the GPU lane. The rules check the options: the
 * words' source must be there, and the rest is bounded.
 */
export function newGenerateMusicJob(
  id: string,
  uid: string,
  options: GenerateMusicOptions,
  now: string,
) {
  return {
    id,
    uid,
    type: 'GENERATE_MUSIC',
    status: 'QUEUED',
    submission: null,
    sourceId: null,
    generateMusicOptions: options,
    stages: [
      { name: 'LYRICS', lane: 'GPU', status: 'PENDING' },
      { name: 'SING', lane: 'GPU', status: 'PENDING' },
      { name: 'ARTWORK', lane: 'GPU', status: 'PENDING' },
    ],
    workerId: null,
    leaseExpiresAt: null,
    attempts: 0,
    maxAttempts: 2,
    error: null,
    createdAt: now,
    updatedAt: now,
    startedAt: null,
    endedAt: null,
  } satisfies Job;
}

/** What one Keep or Discard writes. Exactly the fields the rules allow. */
export interface TrackDecision {
  readonly status: TrackStatus;
  readonly decidedBy: string;
  readonly decidedAt: string;
}

export function trackDecision(
  uid: string,
  status: TrackStatus,
  at: Date = new Date(),
): TrackDecision {
  return { status, decidedBy: uid, decidedAt: at.toISOString() };
}

/**
 * Where the worker's file sits inside its workspace, as the loopback file
 * server wants it: `music/generated/trk_….wav`. Null when the path is not
 * under a `music` folder, which the server would refuse anyway.
 */
export function workspaceKey(localPath: string): string | null {
  const normalised = localPath.split('\\').join('/');
  const index = normalised.lastIndexOf('/music/');
  return index === -1 ? null : normalised.slice(index + 1);
}

/**
 * The music video job a client is allowed to write. Mirrors
 * `MUSIC_VIDEO_PIPELINE`: one stage, VISUALIZE, on the CPU lane. The rules
 * accept it only for a track that was kept.
 */
export function newMusicVideoJob(id: string, uid: string, options: MusicVideoOptions, now: string) {
  return {
    id,
    uid,
    type: 'MUSIC_VIDEO',
    status: 'QUEUED',
    submission: null,
    sourceId: null,
    musicVideoOptions: options,
    // The background is painted first when the track has none (stages/artwork.py).
    stages: [
      { name: 'ARTWORK', lane: 'GPU', status: 'PENDING' },
      { name: 'VISUALIZE', lane: 'CPU', status: 'PENDING' },
    ],
    workerId: null,
    leaseExpiresAt: null,
    attempts: 0,
    maxAttempts: 2,
    error: null,
    createdAt: now,
    updatedAt: now,
    startedAt: null,
    endedAt: null,
  } satisfies Job;
}

@Injectable({ providedIn: 'root' })
export class TracksRepository {
  private readonly db = inject(FirestoreGateway);

  tracks(): Live<Track[]> {
    return this.db.live<Track>(TRACKS_QUERY);
  }

  /** Every music video clip, for following a track to its publication. */
  videoClips(): Live<Clip[]> {
    return this.db.live<Clip>(MUSIC_VIDEO_CLIPS_QUERY);
  }

  /** Music video jobs still drawing, or that failed. */
  videoJobs(): Live<Job[]> {
    return this.db.live<Job>(MUSIC_VIDEO_JOBS_QUERY);
  }

  recentTrends(): Live<Trend[]> {
    return this.db.live<Trend>(RECENT_TRENDS_QUERY);
  }

  /** A fresh id for an upload's folder under `notes/{uid}/`. */
  newUploadId(): string {
    return this.db.newId('jobs');
  }

  /** Ask the PC for a new song. Its takes arrive here as NEW tracks. */
  async makeSong(uid: string, options: GenerateMusicOptions): Promise<string> {
    const id = this.db.newId('jobs');
    await this.db.create(
      'jobs',
      { ...newGenerateMusicJob(id, uid, options, new Date().toISOString()) },
      id,
    );
    return id;
  }

  /** Ask the PC to draw a kept track's videos: the full one, a Short, or both. */
  async makeVideos(trackId: string, uid: string, shapes: VideoShapes): Promise<string> {
    if (!shapes.full && !shapes.short)
      throw new Error('Choose the full video, the Short, or both.');
    const id = this.db.newId('jobs');
    await this.db.create(
      'jobs',
      {
        ...newMusicVideoJob(
          id,
          uid,
          { trackId, full: shapes.full, short: shapes.short },
          new Date().toISOString(),
        ),
      },
      id,
    );
    return id;
  }

  /**
   * Delete a track from the library. Only the record goes from here: the file
   * is on the PC, and the worker moves it to the bin once no track names it
   * (clipforge/scheduler/tidy_tracks.py). Videos already made from it stay.
   */
  async remove(trackId: string): Promise<void> {
    await this.db.remove('tracks', trackId);
  }

  async decide(trackId: string, uid: string, status: TrackStatus): Promise<void> {
    await this.db.update('tracks', trackId, { ...trackDecision(uid, status) });
  }
}
