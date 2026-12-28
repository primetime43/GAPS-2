import { confirmationMode } from '../../services/exclusion-confirmations';
import { CommonModule } from '@angular/common';
import { Component, DestroyRef, OnInit, inject } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { exhaustMap, takeWhile, timer } from 'rxjs';
import { I18nService } from '../../services/i18n.service';
import { ExportFormat, ExportRow, ExportService } from '../../services/export.service';
import { MediaLibrary } from '../../models/media-server.model';
import { ActiveServer, ActiveServerService } from '../../services/active-server.service';
import { ScanLibrarySelectionService } from '../../services/scan-library-selection.service';
import { DiscoveryHeaderComponent } from '../discovery-header/discovery-header.component';
import { MissingTabsComponent } from '../missing-tabs/missing-tabs.component';
import { CardLoaderComponent, CARD_BATCH_SIZE } from '../result-pagination/card-loader.component';
import { ResultPaginationComponent } from '../result-pagination/result-pagination.component';
import { ConfirmModalComponent } from '../confirm-modal/confirm-modal.component';
import { TranslatePipe } from '../../pipes/translate.pipe';
import {
  CompletenessStatus, EpisodeExclusion, IncompleteShow, TvCompletenessService,
} from '../../services/tv-completeness.service';

const EPISODE_VIEWS = ['all', 'owned', 'missing'] as const;
type EpisodeView = typeof EPISODE_VIEWS[number];
const INCLUDE_SPECIALS_KEY = 'gaps-tv-completeness-include-specials';

interface EpisodeTableShow extends IncompleteShow {
  exclusion?: { wholeShow: boolean; episodeCount: number };
}

@Component({
  selector: 'app-tv-completeness',
  standalone: true,
  imports: [CommonModule, FormsModule, RouterLink, ConfirmModalComponent, DiscoveryHeaderComponent, MissingTabsComponent, ResultPaginationComponent, CardLoaderComponent, TranslatePipe],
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
  readonly i18n = inject(I18nService);
  private readonly exporter = inject(ExportService);
  filtersOpen = false;
  readonly resultOptions = { year: '', sort: 'default', descending: false };
  readonly exclusionOptions = { ...this.resultOptions };

  get options() {
    return this.showExclusions ? this.exclusionOptions : this.resultOptions;
  }

  get years(): number[] {
    const shows = this.showExclusions ? this.excludedShows : this.status?.result?.shows ?? [];
    return [...new Set(shows.map(show => show.year).filter((year): year is number => year != null))].sort((a, b) => b - a);
  }

  get filterCount(): number {
    return Number(!!this.options.year) + Number(!!(this.showExclusions ? this.exclusionLibrary : this.library))
      + Number(this.showExclusions ? this.includeExcludedSpecials : this.includeSpecials);
  }

  resetFilters(): void {
    this.options.year = '';
    if (this.showExclusions) this.exclusionQuery = this.exclusionLibrary = '';
    else this.query = this.library = '';
    this.setIncludeSpecials(false);
  }

  get directionHint() {
    const { sort, descending } = this.options;
    const labels = sort === 'name' || sort === 'library' ? ['az', 'za']
      : sort === 'year' ? ['oldest', 'newest'] : ['lowHigh', 'highLow'];
    return labels.map((_, i) => 'discovery.sort.' + labels[descending ? 1 - i : i]);
  }

  private sorted(shows: EpisodeTableShow[], options: typeof this.resultOptions): EpisodeTableShow[] {
    const { sort, descending } = options;
    if (sort === 'default') return shows;
    const value = (show: EpisodeTableShow) => sort === 'year' ? show.year
      : sort === 'seasons' ? show.affectedSeasonCount : show.exclusion?.episodeCount ?? show.missingEpisodeCount;
    return shows.sort((a, b) => {
      if (sort === 'year' && (a.year == null || b.year == null)) return Number(a.year == null) - Number(b.year == null);
      const delta = sort === 'name' || sort === 'library'
        ? a[sort].localeCompare(b[sort], undefined, { numeric: true }) : Number(value(a)) - Number(value(b));
      return (descending ? -delta : delta) || a.name.localeCompare(b.name);
    });
  }

  async exportResults(format: ExportFormat): Promise<void> {
    const rows: ExportRow[] = [];
    for (const show of this.showExclusions ? this.visibleExclusions : this.visibleShows) {
      const base = { Show: show.name, Year: show.year ?? '', Library: show.library, TMDB: show.tmdbId };
      if (show.exclusion?.wholeShow) rows.push({ ...base, Scope: 'Show', Status: 'Excluded' });
      for (const { season, episodes } of this.seasonRows(show)) {
        const parent = { ...base, Season: season.number };
        if (this.showExclusions && season.wholeSeason) rows.push({ ...parent, Scope: 'Season', Status: 'Excluded' });
        for (const episode of episodes) {
          rows.push({ ...parent, Scope: 'Episode', Episode: this.episodeCode(season.number, episode.number),
            Title: episode.name, AirDate: episode.airDate,
            Status: this.showExclusions ? 'Excluded' : episode.owned ? 'Owned' : 'Missing' });
        }
      }
    }
    if (!rows.length) return;
    try {
      await this.exporter.exportRows(rows, format, this.showExclusions ? 'episode-exclusions' : 'episodes', 'Episodes');
    } catch {
      this.error = this.i18n.translate('tvCompleteness.exportFailed');
    }
  }

  library = '';
  query = '';
  exclusionQuery = '';
  exclusionLibrary = '';
  includeExcludedSpecials = false;
  private resultsCardLimit = CARD_BATCH_SIZE;
  private exclusionsCardLimit = CARD_BATCH_SIZE;

  get cardLimit(): number {
    return this.showExclusions ? this.exclusionsCardLimit : this.resultsCardLimit;
  }

  loadMoreCards(): void {
    if (this.showExclusions) this.exclusionsCardLimit += CARD_BATCH_SIZE;
    else this.resultsCardLimit += CARD_BATCH_SIZE;
  }

  private resultsPage = 1;
  private exclusionsPage = 1;
  get page(): number {
    return this.showExclusions ? this.exclusionsPage : this.resultsPage;
  }
  set page(page: number) {
    if (page === 1) {
      if (this.showExclusions) this.exclusionsCardLimit = CARD_BATCH_SIZE;
      else this.resultsCardLimit = CARD_BATCH_SIZE;
    }
    if (this.showExclusions) this.exclusionsPage = page;
    else this.resultsPage = page;
  }
  readonly pageSize = 50;
  includeSpecials = this.loadIncludeSpecials();
  private readonly resultsExpansion = new Map<string, Set<number>>();
  private readonly exclusionsExpansion = new Map<string, Set<number>>();
  showExclusions = false;
  excludedShows: EpisodeTableShow[] = [];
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

  get visibleShows(): EpisodeTableShow[] {
    const shows = this.sorted(this.filteredShows, this.resultOptions);
    if (this.episodeView !== 'owned' || !this.status?.result?.includesOwnedEpisodes) return shows;
    return shows.filter(show => show.seasons.some(season => season.episodes.length > season.missingCount));
  }

  private get filteredShows(): EpisodeTableShow[] {
    const query = this.query.trim().toLowerCase();
    return this.incompleteShows.filter(show =>
      (!this.resultOptions.year || String(show.year) === this.resultOptions.year) &&
      (!this.library || show.library === this.library) && show.name.toLowerCase().includes(query));
  }

  private exclusionSources(library?: string): string[] {
    // The scan API joins the libraries sharing a server-wide rule.
    if (!library) return [];
    return this.status?.result?.libraries.includes(library) ? [library] : library.split(', ');
  }

  get exclusionLibraries(): string[] {
    return [...new Set(this.excludedShows.flatMap(show => this.exclusionSources(show.library)))].sort();
  }

  get visibleExclusions(): EpisodeTableShow[] {
    const query = this.exclusionQuery.trim().toLowerCase();
    return this.sorted(this.excludedShows.flatMap(show => {
      if (this.exclusionOptions.year && String(show.year) !== this.exclusionOptions.year) return [];
      if ((this.exclusionLibrary && !this.exclusionSources(show.library).includes(this.exclusionLibrary)) ||
          !show.name.toLowerCase().includes(query)) return [];
      if (this.includeExcludedSpecials || !show.seasons.some(season => season.number === 0)) return [show];
      const seasons = show.seasons.filter(season => season.number !== 0);
      if (!seasons.length && !show.exclusion?.wholeShow) return [];
      return [{
        ...show, seasons, affectedSeasonCount: seasons.length,
        exclusion: {
          wholeShow: !!show.exclusion?.wholeShow,
          episodeCount: seasons.reduce((sum, season) => sum + season.episodes.length, 0),
        },
      }];
    }), this.exclusionOptions);
  }

  get episodeCounts(): Record<EpisodeView, number> {
    let owned = 0;
    let missing = 0;
    for (const show of this.filteredShows) {
      missing += show.missingEpisodeCount;
      for (const season of show.seasons) owned += season.episodes.length - season.missingCount;
    }
    return { all: owned + missing, owned, missing };
  }

  episodeCode(season: number, episode: number): string {
    return 'S' + String(season).padStart(2, '0') + 'E' + String(episode).padStart(2, '0');
  }

  toggleLibrary(library: string): void {
    this.selected = this.selected.includes(library)
      ? this.selected.filter(name => name !== library)
      : [...this.selected, library];
    if (this.server) this.scanLibraries.save('episodes', this.server.source, this.server.server, this.selected);
  }

  setIncludeSpecials(include: boolean): void {
    this.page = 1;
    if (this.showExclusions) {
      this.includeExcludedSpecials = include;
      return;
    }
    this.includeSpecials = include;
    try { localStorage.setItem(INCLUDE_SPECIALS_KEY, String(include)); } catch { /* storage can be disabled */ }
  }

  get expansion() {
    return this.showExclusions ? this.exclusionsExpansion : this.resultsExpansion;
  }

  selectView(view: EpisodeView): void {
    if (this.episodeView !== view) {
      this.resultsPage = 1;
      this.resultsCardLimit = CARD_BATCH_SIZE;
    }
    this.episodeView = view;
    this.showExclusions = false;
  }

  goToPage(page: number, anchor: HTMLElement): void {
    this.page = page;
    this.expansion.clear();
    anchor.scrollIntoView({ block: 'start' });
  }

  displayExclusions(show: boolean): void {
    this.showExclusions = show;
  }

  display = this.readDisplay();

  private readDisplay(): string {
    try { return localStorage.getItem('gaps-episodes-display') === 'cards' ? 'cards' : 'table'; }
    catch { return 'table'; }
  }

  setDisplay(mode: string): void {
    this.display = mode;
    try { localStorage.setItem('gaps-episodes-display', mode); } catch { /* Optional preference. */ }
  }

  hasExpandableShows(shows: EpisodeTableShow[]): boolean {
    return shows.some(show => !this.showExclusions || show.seasons.length > 0);
  }

  anyShowOpen(shows: EpisodeTableShow[]): boolean {
    return shows.some(show => (!this.showExclusions || show.seasons.length > 0)
      && this.expansion.has(show.tmdbId + '/' + show.library));
  }

  togglePageShows(shows: EpisodeTableShow[]): void {
    const collapse = this.anyShowOpen(shows);
    for (const show of shows) {
      if (this.showExclusions && !show.seasons.length) continue;
      const key = show.tmdbId + '/' + show.library;
      if (collapse) this.expansion.delete(key);
      else this.expansion.set(key, new Set());
    }
  }

  toggleShow(key: string): void {
    if (!this.expansion.delete(key)) this.expansion.set(key, new Set());
  }

  toggleSeason(key: string, number: number): void {
    const seasons = this.expansion.get(key);
    if (seasons && !seasons.delete(number)) seasons.add(number);
  }

  seasonRows(show: IncompleteShow) {
    if (this.showExclusions) return show.seasons.map(season => ({ season, episodes: season.episodes }));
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

  pendingAction: { exclusion: EpisodeExclusion; exclude: boolean; message: string } | null = null;

  saveExclusion(exclusion: EpisodeExclusion, exclude: boolean): void {
    if (!this.server || this.saving || this.scanning || this.pendingAction) return;
    const { tmdbId, season, episode } = exclusion;
    const libraryNames = exclude
      ? (this.status?.result?.shows ?? []).filter(show => show.tmdbId === tmdbId).map(show => show.library)
      : this.exclusionSources(this.status?.exclusions.find(rule =>
        rule.tmdbId === tmdbId && rule.season === season && rule.episode === episode)?.library);
    const libraries = [...new Set(libraryNames.filter(Boolean))].sort();
    if (libraries.length > 1 || confirmationMode('episodes') !== 'off') {
      const scope = season == null ? '' : episode == null
        ? this.i18n.translate('tvCompleteness.seasonNumber', { number: season }) : this.episodeCode(season, episode);
      const name = [exclusion.name, scope].filter(Boolean).join(' · ');
      let message = this.i18n.translate(exclude ? 'confirmations.exclude' : 'recommended.confirmRestoreTitle', { name });
      if (libraries.length > 1) {
        message += ' ' + this.i18n.translate('confirmations.sharedLibraries', { libraries: libraries.join(', ') });
      }
      this.pendingAction = { exclusion, exclude, message };
      return;
    }
    this.applyExclusion(exclusion, exclude);
  }


  confirmAction(): void {
    const action = this.pendingAction;
    this.pendingAction = null;
    if (action) this.applyExclusion(action.exclusion, action.exclude);
  }

  private applyExclusion(exclusion: EpisodeExclusion, exclude: boolean): void {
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
    this.buildExclusions(status.exclusions);
    if (!status.result?.shows.some(show => String(show.year) === this.resultOptions.year)) this.resultOptions.year = '';
    if (!this.excludedShows.some(show => String(show.year) === this.exclusionOptions.year)) this.exclusionOptions.year = '';
    if (!this.exclusionLibraries.includes(this.exclusionLibrary)) this.exclusionLibrary = '';
    this.resultsPage = Math.min(this.resultsPage, Math.max(1, Math.ceil(this.visibleCount / this.pageSize)));
    this.exclusionsPage = Math.min(this.exclusionsPage, Math.max(1, Math.ceil(this.visibleExclusions.length / this.pageSize)));
  }

  private buildExclusions(exclusions: EpisodeExclusion[]): void {
    const shows = new Map<number, EpisodeTableShow & { exclusion: NonNullable<EpisodeTableShow['exclusion']> }>();
    for (const exclusion of exclusions) {
      const { tmdbId, name, year, posterUrl, library, season: seasonNumber, episode } = exclusion;
      let show = shows.get(tmdbId);
      if (!show) {
        show = { tmdbId, name: name || 'TMDB #' + tmdbId, library: library ?? '', year: year ?? null, posterUrl,
          seasons: [], missingEpisodeCount: 0, affectedSeasonCount: 0, exclusion: { wholeShow: false, episodeCount: 0 } };
        shows.set(tmdbId, show);
      }
      if (seasonNumber === null) {
        show.exclusion.wholeShow = true;
        continue;
      }
      let season = show.seasons.find(candidate => candidate.number === seasonNumber);
      if (!season) {
        season = { number: seasonNumber, wholeSeason: false, missingCount: 0, episodes: [] };
        show.seasons.push(season);
      }
      if (episode === null) {
        season.wholeSeason = true;
      } else {
        season.episodes.push({ number: episode, name: exclusion.episodeName ?? '', airDate: exclusion.airDate ?? '' });
        show.exclusion.episodeCount++;
      }
    }
    this.excludedShows = [...shows.values()].sort((a, b) => a.name.localeCompare(b.name));
    for (const show of this.excludedShows) {
      show.seasons.sort((a, b) => a.number - b.number);
      show.affectedSeasonCount = show.seasons.length;
      for (const season of show.seasons) season.episodes.sort((a, b) => a.number - b.number);
    }
  }

  restore(show: IncompleteShow, season: number | null = null, episode: number | null = null): void {
    this.saveExclusion({ tmdbId: show.tmdbId, name: show.name, season, episode }, false);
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
