import type { Clip, Job, Publication, Track } from '@clipforge/contracts';
import { describe, expect, it } from 'vitest';

import {
  defaultShapes,
  filterByVideo,
  hasVideo,
  shapeOf,
  summarise,
  trackIdOf,
  videosByTrack,
} from './track-videos';

const NOW = new Date('2026-12-06T12:00:00Z');

const clip = (id: string, overrides: Partial<Clip> = {}): Clip => ({
  id,
  uid: 'alice',
  candidateId: 'track-trk_1',
  location: 'LOCAL',
  localPath: `P:/workspace/clips/${id}.mp4`,
  review: 'PENDING',
  trackId: 'trk_1',
  widthPx: 1920,
  heightPx: 1080,
  renderProfile: 'music-16x9',
  createdAt: '2026-12-01T10:00:00Z',
  ...overrides,
});

const short = (id: string, overrides: Partial<Clip> = {}): Clip =>
  clip(id, { widthPx: 1080, heightPx: 1920, renderProfile: 'music-short-9x16', ...overrides });

const job = (id: string, overrides: Partial<Job> = {}): Job => ({
  id,
  uid: 'alice',
  type: 'MUSIC_VIDEO',
  status: 'QUEUED',
  sourceId: null,
  submission: null,
  musicVideoOptions: { trackId: 'trk_1', full: true, short: true },
  stages: [{ name: 'VISUALIZE', lane: 'CPU', status: 'PENDING' }],
  workerId: null,
  leaseExpiresAt: null,
  attempts: 0,
  maxAttempts: 2,
  error: null,
  createdAt: '2026-12-02T10:00:00Z',
  updatedAt: '2026-12-02T10:00:00Z',
  startedAt: null,
  endedAt: null,
  ...overrides,
});

const published = (clipId: string): Publication => ({
  id: `pub-${clipId}`,
  clipId,
  uid: 'alice',
  platform: 'YOUTUBE',
  state: 'PUBLISHED',
  externalUrl: `https://youtu.be/${clipId}`,
  createdAt: '2026-12-03T10:00:00Z',
  publishedAt: '2026-12-03T10:05:00Z',
});

const track = (id: string, status: Track['status'] = 'KEPT'): Track => ({
  id,
  title: id,
  prompt: 'amapiano',
  seconds: 120,
  instrumental: false,
  model: 'ACE-Step 1.5',
  licence: 'MIT',
  localPath: `P:/workspace/music/generated/${id}.wav`,
  status,
  createdAt: '2026-11-21T00:00:00Z',
});

describe('track videos', () => {
  it('finds the track of a remake that lost trackId, through its candidate', () => {
    expect(trackIdOf(clip('a'))).toBe('trk_1');
    expect(trackIdOf(clip('b', { trackId: null, candidateId: 'track-trk_9' }))).toBe('trk_9');
    expect(trackIdOf(clip('c', { trackId: null, candidateId: 'cand_123' }))).toBeNull();
  });

  it('tells a Short from the full video', () => {
    expect(shapeOf(clip('a'))).toBe('FULL');
    expect(shapeOf(short('b'))).toBe('SHORT');
    expect(shapeOf(clip('c', { renderProfile: null, widthPx: 720, heightPx: 1280 }))).toBe('SHORT');
  });

  it('follows each video from review to its publication, full one first', () => {
    const videos = videosByTrack(
      [short('s', { review: 'PENDING' }), clip('f', { review: 'APPROVED' })],
      [],
      new Map([['f', [published('f')]]]),
      [],
      NOW,
    ).get('trk_1')!;
    expect(videos.videos.map((v) => [v.shape, v.stage, v.url])).toEqual([
      ['FULL', 'PUBLISHED', 'https://youtu.be/f'],
      ['SHORT', 'REVIEW', null],
    ]);
    expect(summarise(videos)).toEqual({ label: '1 of 2 published', tone: 'done' });
  });

  it('shows only the newest version of a remade video', () => {
    const videos = videosByTrack(
      [
        clip('v1', { lineageId: 'v1', version: 1, review: 'APPROVED', supersededAt: 'x' }),
        clip('v2', { lineageId: 'v1', version: 2, trackId: null }),
      ],
      [],
      new Map(),
      [],
      NOW,
    ).get('trk_1')!;
    expect(videos.videos.map((v) => v.clip.id)).toEqual(['v2']);
  });

  it('reads an approved video that is queued to publish from the publish job', () => {
    const publish = { ...job('p'), type: 'PUBLISH' as const, clipId: 'f', musicVideoOptions: null };
    const videos = videosByTrack(
      [clip('f', { review: 'APPROVED' })],
      [],
      new Map(),
      [publish],
      NOW,
    ).get('trk_1')!;
    expect(videos.videos[0]!.stage).toBe('QUEUED');
    expect(summarise(videos).label).toBe('Publish queued');
  });

  it('counts a video being drawn, and a failure only when nothing came after it', () => {
    const drawing = videosByTrack([], [job('j', { status: 'RUNNING' })], new Map(), [], NOW);
    expect(drawing.get('trk_1')!.making?.id).toBe('j');
    expect(hasVideo(drawing.get('trk_1'))).toBe(true);
    expect(summarise(drawing.get('trk_1')).label).toBe('Video being made');

    const failedThenMade = videosByTrack(
      [clip('f', { createdAt: '2026-12-04T00:00:00Z' })],
      [job('old', { status: 'FAILED', createdAt: '2026-12-02T00:00:00Z' })],
      new Map(),
      [],
      NOW,
    ).get('trk_1')!;
    expect(failedThenMade.failed).toBeNull();

    const justFailed = videosByTrack([], [job('j', { status: 'FAILED' })], new Map(), [], NOW);
    expect(justFailed.get('trk_1')!.failed?.id).toBe('j');
    expect(hasVideo(justFailed.get('trk_1'))).toBe(false);
    expect(summarise(justFailed.get('trk_1')).label).toBe('Video failed');
  });

  it('filters tracks by whether they have a video; a rejected one does not count', () => {
    const videos = videosByTrack(
      [clip('a', { trackId: 'with' }), clip('r', { trackId: 'rejected', review: 'REJECTED' })],
      [],
      new Map(),
      [],
      NOW,
    );
    const library = [track('with'), track('rejected'), track('none')];
    expect(filterByVideo(library, 'WITH', videos).map((t) => t.id)).toEqual(['with']);
    expect(filterByVideo(library, 'WITHOUT', videos).map((t) => t.id)).toEqual([
      'rejected',
      'none',
    ]);
    expect(filterByVideo(library, 'ANY', videos)).toHaveLength(3);
    expect(summarise(videos.get('none')).label).toBe('No video yet');
  });

  it('ticks what the track is missing when choosing videos to make', () => {
    expect(defaultShapes(undefined, true)).toEqual({ full: true, short: true });
    expect(defaultShapes(undefined, false)).toEqual({ full: true, short: false });
    const fullOnly = videosByTrack([clip('f')], [], new Map(), [], NOW).get('trk_1');
    expect(defaultShapes(fullOnly, false)).toEqual({ full: false, short: true });
    const shortOnly = videosByTrack([short('s')], [], new Map(), [], NOW).get('trk_1');
    expect(defaultShapes(shortOnly, true)).toEqual({ full: true, short: false });
  });
});
