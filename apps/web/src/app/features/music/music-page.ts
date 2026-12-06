import { DatePipe, DecimalPipe } from '@angular/common';
import { ActivatedRoute, RouterLink } from '@angular/router';
import {
  ChangeDetectionStrategy,
  Component,
  OnDestroy,
  computed,
  effect,
  inject,
  signal,
} from '@angular/core';
import type { Publication, Track, TrackStatus } from '@clipforge/contracts';

import { JobsRepository } from '../../core/data/jobs';
import { PublishingRepository } from '../../core/data/publishing';
import { TracksRepository, workspaceKey } from '../../core/data/tracks';
import { CLIPFORGE_CONFIG } from '../../core/firebase';
import { HomeRouteService } from '../../core/home-route';
import { PlaybackService } from '../../core/playback';
import { SessionService } from '../../core/session';
import { MakeTrack } from './make-track';
import { TRACK_TABS, type TrackTab, openingTab, tabCounts, tracksIn } from './track-tabs';
import {
  NO_VIDEOS,
  VIDEO_FILTERS,
  type TrackVideo,
  type TrackVideos,
  type VideoFilter,
  defaultShapes,
  filterByVideo,
  hasVideo,
  summarise,
  videosByTrack,
} from './track-videos';

/** Where the tab last chosen is remembered, on this device only. */
const TAB_KEY = 'clipforge.music.tab';
/** The video filter, remembered the same way. */
const FILTER_KEY = 'clipforge.music.videoFilter';
/** Whether Make video starts with the Short ticked: the last choice made. */
const SHORT_KEY = 'clipforge.music.withShort';

/** Where the track that is playing came from. */
interface Playing {
  readonly id: string;
  readonly url: string;
  readonly from: 'this PC' | 'the PC, over the home wifi';
}

/**
 * Generated music: listen, then keep or discard (docs/MUSIC-PLAN.md).
 *
 * A track has no cloud copy. It plays from the PC itself — through the
 * loopback file server when this app is open on the PC, or over the home wifi
 * from a phone (docs/HOME-NETWORK-PLAN.md). Anywhere else the page says so
 * rather than offering a play button that cannot work.
 *
 * The library is shown in tabs by verdict (to listen to, kept, discarded,
 * all), and a track can be deleted: its record goes at once, and the PC moves
 * its file to the bin (docs/MUSIC-PLAN.md, M7).
 *
 * Each track shows what became of it: its videos, each one followed through
 * Review to its publication (track-videos.ts), and the list can be narrowed to
 * the tracks that have no video yet.
 */
@Component({
  selector: 'app-music-page',
  imports: [DatePipe, DecimalPipe, RouterLink, MakeTrack],
  changeDetection: ChangeDetectionStrategy.OnPush,
  templateUrl: './music-page.html',
})
export class MusicPage implements OnDestroy {
  private readonly repository = inject(TracksRepository);
  private readonly session = inject(SessionService);
  private readonly homeRoute = inject(HomeRouteService);
  private readonly playback = inject(PlaybackService);
  private readonly config = inject(CLIPFORGE_CONFIG);
  private readonly publishing = inject(PublishingRepository);
  private readonly jobsRepository = inject(JobsRepository);
  private readonly route = inject(ActivatedRoute);

  private readonly live = this.repository.tracks();
  private readonly liveClips = this.repository.videoClips();
  private readonly liveVideoJobs = this.repository.videoJobs();
  private readonly livePublishJobs = this.jobsRepository.watchPublishJobs();
  /** Publish attempts of the approved music videos, by clip id. */
  private readonly publications = signal<ReadonlyMap<string, readonly Publication[]>>(new Map());
  private publicationsAsked: string | null = null;
  protected readonly tracks = this.live.data;
  protected readonly loadError = this.live.error;
  protected readonly atHome = this.homeRoute.home;
  protected readonly routeOffered = computed(() => this.homeRoute.url() !== null);

  protected readonly playing = signal<Playing | null>(null);
  protected readonly opening = signal<string | null>(null);
  protected readonly notes = signal<Record<string, string>>({});
  protected readonly deciding = signal<string | null>(null);
  /** The track whose Make video is being started. */
  protected readonly making = signal<string | null>(null);
  /** The track whose Make video chooser is open, and what is ticked in it. */
  protected readonly choosing = signal<{ id: string; full: boolean; short: boolean } | null>(null);

  /** Every track's videos, by track id; empty until the clips have answered. */
  protected readonly videos = computed<ReadonlyMap<string, TrackVideos>>(() =>
    videosByTrack(
      this.liveClips.data() ?? [],
      this.liveVideoJobs.data() ?? [],
      this.publications(),
      this.livePublishJobs.data() ?? [],
    ),
  );
  /** Until the clips arrive, "no video yet" would be a guess. */
  protected readonly videosKnown = computed(() => this.liveClips.data() !== null);

  protected readonly filters = VIDEO_FILTERS;
  protected readonly filter = signal<VideoFilter>(readFilter());
  /** The tracks the video filter lets through, before the tab picks from them. */
  private readonly filtered = computed(() =>
    this.videosKnown()
      ? filterByVideo(this.tracks() ?? [], this.filter(), this.videos())
      : (this.tracks() ?? []),
  );
  /** The track a link asked for (`/music?track=…`), shown and scrolled to. */
  protected readonly focused = signal<string | null>(
    this.route.snapshot.queryParamMap.get('track'),
  );

  protected readonly counts = computed(() => {
    const all = this.tracks() ?? [];
    return {
      total: all.length,
      kept: all.filter((track) => track.status === 'KEPT').length,
      waiting: all.filter((track) => track.status === 'NEW').length,
      keptWithoutVideo: this.videosKnown()
        ? all.filter((track) => track.status === 'KEPT' && !hasVideo(this.videos().get(track.id)))
            .length
        : null,
    };
  });

  protected readonly tabs = TRACK_TABS;
  /** The tab a person picked; null until they pick one, then it sticks. */
  private readonly picked = signal<TrackTab | null>(null);
  protected readonly tab = computed(
    () => this.picked() ?? openingTab(this.tracks() ?? [], readTab()),
  );
  protected readonly tabCounts = computed(() => tabCounts(this.filtered()));
  protected readonly shown = computed(() => tracksIn(this.filtered(), this.tab()));

  /** The track whose Delete is waiting for a yes. */
  protected readonly confirming = signal<string | null>(null);
  protected readonly deleting = signal<string | null>(null);
  /** "Delete all discarded" is waiting for a yes. */
  protected readonly confirmingAll = signal(false);

  constructor() {
    // A link from a clip names its track: show it whatever tab or filter was
    // last used, then bring it into view once it is drawn.
    const focus = this.focused();
    if (focus) {
      this.picked.set('ALL');
      this.filter.set('ANY');
      effect(() => {
        const ready = (this.tracks() ?? []).some((track) => track.id === focus);
        if (!ready) return;
        setTimeout(() =>
          document
            .getElementById(`track-${focus}`)
            ?.scrollIntoView({ behavior: 'smooth', block: 'center' }),
        );
      });
    }

    // Publish attempts are a subcollection per clip, so they are read once per
    // approved music video, and again only when an approved video appears or
    // a publish job changes state: a heartbeat on a job is not a reason.
    effect(() => {
      const approved = (this.liveClips.data() ?? [])
        .filter((clip) => clip.review === 'APPROVED')
        .map((clip) => clip.id)
        .sort();
      const touched = (this.livePublishJobs.data() ?? [])
        .filter((job) => job.clipId && approved.includes(job.clipId))
        .map((job) => `${job.id}:${job.status}`)
        .sort();
      const asked = `${approved.join(',')}|${touched.join(',')}`;
      if (asked === this.publicationsAsked) return;
      this.publicationsAsked = asked;
      void this.loadPublications(approved);
    });
  }

  ngOnDestroy(): void {
    this.live.release();
    this.liveClips.release();
    this.liveVideoJobs.release();
    this.livePublishJobs.release();
  }

  private async loadPublications(clipIds: readonly string[]): Promise<void> {
    const entries = await Promise.all(
      clipIds.map(
        async (id) => [id, await this.publishing.loadPublications(id).catch(() => [])] as const,
      ),
    );
    this.publications.set(new Map(entries));
  }

  protected readonly hasVideo = hasVideo;

  protected videosOf(track: Track): TrackVideos {
    return this.videos().get(track.id) ?? NO_VIDEOS;
  }

  protected summaryOf(track: Track) {
    return summarise(this.videos().get(track.id));
  }

  /** Where a video's own page is: Review until it is approved, then Publish. */
  protected linkOf(video: TrackVideo): string[] {
    return video.clip.review === 'APPROVED'
      ? ['/publish', video.clip.id]
      : ['/review', video.clip.id];
  }

  protected pickFilter(filter: VideoFilter): void {
    this.filter.set(filter);
    this.confirming.set(null);
    this.confirmingAll.set(false);
    try {
      localStorage.setItem(FILTER_KEY, filter);
    } catch {
      // No storage: the filter is simply not remembered.
    }
  }

  /** Open the chooser with what the track does not have yet already ticked. */
  protected chooseVideos(track: Track): void {
    const shapes = defaultShapes(this.videos().get(track.id), readWithShort());
    this.choosing.set({ id: track.id, ...shapes });
  }

  protected tick(shape: 'full' | 'short', on: boolean): void {
    const open = this.choosing();
    if (open) this.choosing.set({ ...open, [shape]: on });
  }

  protected async play(track: Track): Promise<void> {
    if (this.playing()?.id === track.id) return;
    this.opening.set(track.id);
    this.note(track.id, null);
    try {
      // The PC itself first: no route, no copy, nothing in between.
      const key = workspaceKey(track.localPath);
      if (key && (await this.playback.probeLocalServer())) {
        this.playing.set({
          id: track.id,
          url: `${this.config.localServerOrigin}/${key}`,
          from: 'this PC',
        });
        return;
      }
      const url = await this.homeRoute.mediaUrl('track', track.id);
      if (url) {
        this.playing.set({ id: track.id, url, from: 'the PC, over the home wifi' });
        return;
      }
      this.note(
        track.id,
        this.atHome()
          ? 'The PC answered, but does not have this file any more.'
          : this.routeOffered()
            ? 'Tracks play from the PC. Join the home wifi, or open the desktop app on the PC.'
            : 'Tracks play from the PC. Open the desktop app there, or ask an admin to switch the home wifi route on (Worker page).',
      );
    } finally {
      this.opening.set(null);
    }
  }

  /**
   * Draw a kept track's videos: the full track at 16:9, a Short of its
   * strongest stretch at 9:16, or both — as ticked in the chooser
   * (docs/MUSIC-PLAN.md, M4). They arrive in Review, and are published from
   * there like any clip; the track follows them (track-videos.ts).
   */
  protected async makeVideos(track: Track): Promise<void> {
    const uid = this.session.uid;
    const chosen = this.choosing();
    if (!uid || track.status !== 'KEPT' || chosen?.id !== track.id) return;
    if (!chosen.full && !chosen.short) return;
    this.making.set(track.id);
    try {
      await this.repository.makeVideos(track.id, uid, chosen);
      writeWithShort(chosen.short);
      this.choosing.set(null);
    } catch (error) {
      this.note(track.id, error instanceof Error ? error.message : String(error));
    } finally {
      this.making.set(null);
    }
  }

  /** Keep or Discard; pressing the verdict a track already has undoes it. */
  protected async decide(track: Track, status: Exclude<TrackStatus, 'NEW'>): Promise<void> {
    const uid = this.session.uid;
    if (!uid) return;
    this.deciding.set(track.id);
    try {
      await this.repository.decide(track.id, uid, track.status === status ? 'NEW' : status);
    } catch (error) {
      this.note(track.id, error instanceof Error ? error.message : String(error));
    } finally {
      this.deciding.set(null);
    }
  }

  protected pickTab(tab: TrackTab): void {
    this.picked.set(tab);
    this.confirming.set(null);
    this.confirmingAll.set(false);
    try {
      localStorage.setItem(TAB_KEY, tab);
    } catch {
      // No storage (a private window): the tab is simply not remembered.
    }
  }

  /** Delete one track: its record now, its file to the PC's bin later. */
  protected async remove(track: Track): Promise<void> {
    this.deleting.set(track.id);
    try {
      if (this.playing()?.id === track.id) this.playing.set(null);
      await this.repository.remove(track.id);
      this.confirming.set(null);
    } catch (error) {
      this.note(track.id, error instanceof Error ? error.message : String(error));
    } finally {
      this.deleting.set(null);
    }
  }

  /** Clear the Discarded tab in one go. */
  protected async removeDiscarded(): Promise<void> {
    // What the button counted: the Discarded tab as the video filter shows it.
    const discarded = tracksIn(this.filtered(), 'DISCARDED');
    this.deleting.set('ALL');
    try {
      if (discarded.some((track) => track.id === this.playing()?.id)) this.playing.set(null);
      await Promise.all(discarded.map((track) => this.repository.remove(track.id)));
    } catch (error) {
      this.note('ALL', error instanceof Error ? error.message : String(error));
    } finally {
      this.deleting.set(null);
      this.confirmingAll.set(false);
    }
  }

  /** 95 -> '1:35'. */
  protected duration(seconds: number): string {
    const whole = Math.round(seconds);
    return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`;
  }

  protected statusLabel(status: TrackStatus): string {
    return status === 'KEPT' ? 'Kept' : status === 'DISCARDED' ? 'Discarded' : 'Not decided';
  }

  protected noteFor(id: string): string | undefined {
    return this.notes()[id];
  }

  private note(id: string, message: string | null): void {
    const next = { ...this.notes() };
    if (message) next[id] = message;
    else delete next[id];
    this.notes.set(next);
  }
}

function readFilter(): VideoFilter {
  try {
    const stored = localStorage.getItem(FILTER_KEY);
    return VIDEO_FILTERS.find((entry) => entry.filter === stored)?.filter ?? 'ANY';
  } catch {
    return 'ANY';
  }
}

function readWithShort(): boolean {
  try {
    return localStorage.getItem(SHORT_KEY) !== 'false';
  } catch {
    return true;
  }
}

function writeWithShort(on: boolean): void {
  try {
    localStorage.setItem(SHORT_KEY, String(on));
  } catch {
    // No storage: the next chooser starts from the default again.
  }
}

function readTab(): string | null {
  try {
    return localStorage.getItem(TAB_KEY);
  } catch {
    return null;
  }
}
