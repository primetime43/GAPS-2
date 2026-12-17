import { CommonModule } from '@angular/common';
import { Component, DestroyRef, OnInit, inject } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { exhaustMap, takeWhile, timer } from 'rxjs';
import { MediaLibrary } from '../../models/media-server.model';
import { ActiveServer, ActiveServerService } from '../../services/active-server.service';
import { ScanLibrarySelectionService } from '../../services/scan-library-selection.service';
import { DiscoveryHeaderComponent } from '../discovery-header/discovery-header.component';
import { TranslatePipe } from '../../pipes/translate.pipe';
import {
  CompletenessStatus, EpisodeExclusion, IncompleteShow, TvCompletenessService,
} from '../../services/tv-completeness.service';

const EPISODE_VIEWS = ['all', 'owned', 'missing'] as const;
type EpisodeView = typeof EPISODE_VIEWS[number];
const INCLUDE_SPECIALS_KEY = 'gaps-tv-completeness-include-specials';

@Component({
  selector: 'app-tv-completeness',
  standalone: true,
  imports: [CommonModule, FormsModule, RouterLink, DiscoveryHeaderComponent, TranslatePipe],
  templateUrl: './tv-completeness.component.html',
  styleUrl: './tv-completeness.component.scss',
})
export class TvCompletenessComponent implements OnInit {
  private readonly destroyRef = inject(DestroyRef);
  private readonly scanLibraries = inject(ScanLibrarySelectionService);
  private selectionInitialized = false;
  server: ActiveServer | null = null;
  libraries: MediaLibrary[] = [];
  selected: string[] = [];
  status: CompletenessStatus | null = null;
  loading = true;
  scanning = false;
  saving = false;
  error = '';
  library = '';
  query = '';
  includeSpecials = this.loadIncludeSpecials();
  expandedShow = '';
  readonly expandedSeasons = new Set<number>();
  showExclusions = false;
  readonly episodeViews = EPISODE_VIEWS;
  episodeView: EpisodeView = 'missing';

  episodeViewKey(view: EpisodeView): string {
    return `discovery.view.${view}`;
  }

  constructor(private activeServer: ActiveServerService, private completeness: TvCompletenessService) {}

  ngOnInit(): void {
    this.activeServer.getActive().pipe(takeUntilDestroyed(this.destroyRef)).subscribe(server => {
      this.server = server;
      this.libraries = server?.libraries.filter(lib => lib.type === 'show' || lib.type === 'tvshows') ?? [];
      if (server) this.watchStatus(server);
      else this.loading = false;
    });
  }

  get incompleteShows(): IncompleteShow[] {
    const shows = this.status?.result?.shows ?? [];
    if (this.includeSpecials) return shows;
    return shows.flatMap(show => {
      const specials = show.seasons.find(season => season.number === 0);
      if (!specials) return [show];
      const missingEpisodeCount = show.missingEpisodeCount - specials.missingCount;
      if (!missingEpisodeCount) return [];
      return [{
        ...show,
        missingEpisodeCount,
        affectedSeasonCount: show.affectedSeasonCount - Number(specials.missingCount > 0),
        seasons: show.seasons.filter(season => season.number !== 0),
      }];
    });
  }

  get incompleteCount(): number {
    if (this.includeSpecials) return this.status?.result?.incompleteCount ?? 0;
    return new Set(this.incompleteShows.map(show => show.tmdbId)).size;
  }

  get visibleCount(): number {
    return this.visibleShows.length;
  }

  get visibleShows(): IncompleteShow[] {
    const query = this.query.trim().toLowerCase();
    return this.incompleteShows.filter(show =>
      (!this.library || show.library === this.library) && show.name.toLowerCase().includes(query));
  }

  toggleLibrary(library: string): void {
    this.selected = this.selected.includes(library)
      ? this.selected.filter(name => name !== library)
      : [...this.selected, library];
    if (this.server) this.scanLibraries.save('episodes', this.server.source, this.server.server, this.selected);
  }

  setIncludeSpecials(include: boolean): void {
    this.includeSpecials = include;
    try { localStorage.setItem(INCLUDE_SPECIALS_KEY, String(include)); } catch { /* storage can be disabled */ }
  }

  toggleShow(key: string): void {
    this.expandedShow = this.expandedShow === key ? '' : key;
    this.expandedSeasons.clear();
  }

  toggleSeason(number: number): void {
    if (this.expandedSeasons.has(number)) this.expandedSeasons.delete(number);
    else this.expandedSeasons.add(number);
  }

  seasonRows(show: IncompleteShow) {
    const all = this.episodeView === 'all' || !this.status?.result?.includesOwnedEpisodes;
    const owned = this.episodeView === 'owned';
    return show.seasons.map(season => ({
      season,
      episodes: all ? season.episodes : season.episodes.filter(episode => !!episode.owned === owned),
    })).filter(row => row.episodes.length > 0);
  }

  scan(): void {
    if (!this.server || this.loading || this.scanning || this.saving || !this.selected.length) return;
    const server = this.server;
    this.error = '';
    this.scanning = true;
    this.completeness.scan(server.source, [...this.selected]).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: () => this.watchStatus(server),
      error: error => this.reportError(error),
    });
  }

  refresh(): void {
    if (!this.server || this.loading || this.scanning || this.saving) return;
    this.error = '';
    this.loading = true;
    this.watchStatus(this.server);
  }

  exclude(show: IncompleteShow, season: number | null = null, episode: number | null = null): void {
    this.saveExclusion({ tmdbId: show.tmdbId, name: show.name, season, episode }, true);
  }

  saveExclusion(exclusion: EpisodeExclusion, exclude: boolean): void {
    if (!this.server || this.saving || this.scanning) return;
    this.saving = true;
    this.error = '';
    this.completeness.setExclusion(this.server.source, exclusion, exclude)
      .pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
        next: status => {
          this.applyStatus(status);
          if (status.scanning && this.server) this.watchStatus(this.server);
        },
        error: error => this.reportError(error),
      });
  }

  private watchStatus(server: ActiveServer): void {
    timer(0, 2000).pipe(
      exhaustMap(() => this.completeness.status(server.source)),
      takeWhile(status => status.scanning, true),
      takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: status => {
        if (!this.selectionInitialized) {
          const available = [...new Set(this.libraries.map(library => library.title))];
          const draft = this.scanLibraries.read('episodes', server.source, server.server);
          this.selected = (draft ?? status.result?.libraries ?? available).filter(name => available.includes(name));
          this.selectionInitialized = true;
        }
        this.applyStatus(status);
        if (status.scanning) return;
        if (this.library && !status.result?.libraries.includes(this.library)) this.library = '';
      },
      error: error => this.reportError(error),
    });
  }

  private applyStatus(status: CompletenessStatus): void {
    this.status = status;
    this.scanning = status.scanning;
    this.loading = false;
    this.saving = false;
  }

  private reportError(error: { error?: { error?: string } }): void {
    this.error = error.error?.error || 'Could not reach the episode scan service. Try again.';
    this.scanning = false;
    this.loading = false;
    this.saving = false;
  }

  private loadIncludeSpecials(): boolean {
    try { return localStorage.getItem(INCLUDE_SPECIALS_KEY) === 'true'; } catch { return false; }
  }
}
