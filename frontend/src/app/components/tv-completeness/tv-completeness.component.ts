import { OrphanCleanupComponent } from '../orphan-cleanup/orphan-cleanup.component';
import { confirmationMode } from '../../services/exclusion-confirmations';
import { CommonModule } from '@angular/common';
import { Component, DestroyRef, OnInit, inject } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { Subscription, catchError, concatMap, from, finalize, exhaustMap, map, of, retry, takeWhile, throwError, timeout, timer } from 'rxjs';
import { I18nService } from '../../services/i18n.service';
import { ExportFormat, ExportRow, ExportService } from '../../services/export.service';
import { MediaLibrary } from '../../models/media-server.model';
import { ActiveServer, ActiveServerService } from '../../services/active-server.service';
import { ScanLibrarySelectionService } from '../../services/scan-library-selection.service';
import { DiscoveryHeaderComponent } from '../discovery-header/discovery-header.component';
import { MissingTabsComponent } from '../missing-tabs/missing-tabs.component';
import { CardLoaderComponent, CARD_BATCH_SIZE } from '../result-pagination/card-loader.component';
import { PageRead } from '../result-pagination/page-read-retry';
import { ResultSearch } from '../result-pagination/result-search';
import { ResultPaginationComponent } from '../result-pagination/result-pagination.component';
import { ResultLoadingComponent } from '../result-pagination/result-loading.component';
import { ScanActionComponent, ScanPanelComponent } from '../scan-panel/scan-panel.component';
import { ConfirmModalComponent } from '../confirm-modal/confirm-modal.component';
import { TranslatePipe } from '../../pipes/translate.pipe';
import {
  CompletenessStatus, EpisodeExclusion, EpisodeQuery, EpisodeSeason, IncompleteShow, TvCompletenessService,
} from '../../services/tv-completeness.service';

const EPISODE_VIEWS = ['all', 'owned', 'missing'] as const;
type EpisodeView = typeof EPISODE_VIEWS[number];
const INCLUDE_SPECIALS_KEY = 'gaps-tv-completeness-include-specials';

interface EpisodeTableShow extends IncompleteShow {
  exclusion?: { wholeShow: boolean; episodeCount: number };
}

@Component({
  host: { '(input)': 'resultSearch.commit($event)', '(keydown.enter)': 'resultSearch.commit($event)' },
  selector: 'app-tv-completeness',
  standalone: true,
  imports: [CommonModule, FormsModule, RouterLink, OrphanCleanupComponent, ConfirmModalComponent, DiscoveryHeaderComponent,
    MissingTabsComponent, ResultPaginationComponent, ResultLoadingComponent, CardLoaderComponent, TranslatePipe, ScanActionComponent, ScanPanelComponent],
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
  protected previousAt?: string;
  protected stopping = false;
  protected stopped = false;
  private stoppingRun?: string;
  private monitor?: Subscription;
  protected manualScan = false;
  saving = false;
  error = '';
  readonly i18n = inject(I18nService);
  private readonly exporter = inject(ExportService);
  filtersOpen = false;
  readonly resultOptions = { year: '', sort: 'default', descending: false };
  readonly exclusionOptions = { ...this.resultOptions };

  private reading?: Subscription;
  private details = new Subscription();
  protected loadingPage = false;
  protected pageFailure = '';
  protected readonly nextPage = new PageRead();
  protected readonly resultSearch = new ResultSearch();

  private parameters(pinned = true): EpisodeQuery {
    const current = this.status?.window;
    return {
      inline: this.display === 'table', orphans: this.showExclusions && this.orphansOnly,
      ...(pinned && current ? { snapshotId: current.snapshotId } : {}),
      page: this.display === 'cards' ? 1 : this.page,
      display: this.display, excluded: this.showExclusions, view: this.episodeView,
      sort: this.options.sort, descending: this.options.descending,
      year: this.resultOptions.year, library: this.library, specials: this.includeSpecials,
      search: this.query, exyear: this.exclusionOptions.year, exlibrary: this.exclusionLibrary,
      exspecials: this.includeExcludedSpecials, exsearch: this.exclusionQuery,
    };
  }

  private readPage(append = false, retry = false, typing = false): void {
    const previous = this.status?.window;
    if (!this.server || !previous || this.manualScan || this.saving || (append && this.loadingPage)) return;
    this.reading?.unsubscribe();
    const params = this.parameters(!retry);
    if (append) params['page'] = previous.page + 1;
    this.loadingPage = true;
    const source = this.server.source;
    this.reading = this.completeness.status(source, params).pipe(
      this.resultSearch.wait(typing),
      this.nextPage.track(append),
      // Keep the replacement request under the same cancellation and loading state.
      catchError(error => {
        if (error.status !== 409 || retry) return throwError(() => error);
        append = false;
        return this.completeness.status(source, this.parameters(false));
      }),
      takeUntilDestroyed(this.destroyRef), finalize(() => this.loadingPage = false),
    ).subscribe({
      next: status => {
        if (append && status.window?.snapshotId === previous.snapshotId && status.window.page === previous.page + 1) {
          status.window.shows = [...previous.shows, ...status.window.shows];
        }
        this.applyStatus(status);
      },
      error: error => {
        this.reportError(error);
        this.pageFailure = this.error;
      },
    });
  }

  private detailError(error: { status?: number; error?: { error?: string } }): void {
    if (error.status === 409) this.readPage(false, true);
    else this.error = error.error?.error || this.i18n.translate('tvCompleteness.exportFailed');
  }

  loadIssues(event: Event): void {
    const result = this.status?.result;
    if (!this.server || !this.status?.window || !result || result.uncheckedDetails?.length ||
        !(event.target as HTMLDetailsElement).open) return;
    this.details.add(this.completeness.details(this.server.source, { ...this.parameters(), issues: true })
      .pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
        next: data => result.uncheckedDetails = data.details,
        error: err => this.detailError(err),
      }));
  }

  private batchReading?: Subscription;

  private loadExpanded(shows: EpisodeTableShow[]): void {
    this.batchReading?.unsubscribe();
    const expanded = this.expansion;
    const pending = shows.filter(show => !show.seasons.length && show.position && expanded.has(show.tmdbId + '/' + show.library));
    if (!this.server || !pending.length) return;
    if (pending.length === 1) return this.loadSeasons(pending[0]);
    const source = this.server.source;
    const params = this.parameters();
    const batches: EpisodeTableShow[][] = [];
    for (let i = 0; i < pending.length; i += 10) batches.push(pending.slice(i, i + 10));
    // Keep at most one batch in flight. Changing pages or collapsing cancels the queue.
    this.batchReading = from(batches).pipe(
      concatMap(batch => this.completeness.seasonBatch(source, {
        ...params, details: batch.map(show => show.position).join(','),
      }).pipe(map(data => ({ batch, data })))),
      takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: ({ batch, data }) => {
        for (const show of batch) {
          const key = show.tmdbId + '/' + show.library;
          if (!expanded.has(key)) continue;
          const seasons = data.details?.[String(show.position)];
          if (seasons) this.applySeasons(show, seasons, expanded.get(key)!);
          else this.loadSeasons(show); // Older paged server.
        }
      },
      error: err => this.detailError(err),
    });
    this.details.add(this.batchReading);
  }

  private applySeasons(show: EpisodeTableShow, seasons: EpisodeSeason[], expanded: Set<number>): void {
    this.deferred.add(show);
    show.seasons = seasons;
    for (const season of seasons) {
      if (expanded.has(season.number) && season.visible) this.loadEpisodes(show, season);
    }
  }

  private loadSeasons(show: EpisodeTableShow): void {
    if (!this.server || !show.position) return;
    const key = show.tmdbId + '/' + show.library;
    const expanded = this.expansion;
    this.details.add(this.completeness.details(this.server.source, { ...this.parameters(), detail: show.position })
      .pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
        next: data => {
          const open = expanded.get(key);
          if (open) this.applySeasons(show, data.seasons, open);
        },
        error: err => this.detailError(err),
      }));
  }

  private loadEpisodes(show: EpisodeTableShow, season: EpisodeSeason): void {
    if (!this.server || !show.position) return;
    const key = show.tmdbId + '/' + show.library;
    const expanded = this.expansion;
    this.details.add(this.completeness.details(this.server.source, {
      ...this.parameters(), detail: show.position, season: season.number,
    }).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: data => {
        if (expanded.get(key)?.has(season.number)) season.episodes = data.episodes;
      },
      error: err => this.detailError(err),
    }));
  }

  get options() {
    return this.showExclusions ? this.exclusionOptions : this.resultOptions;
  }

  get years(): number[] {
    const window = this.status?.window;
    if (window) return this.showExclusions ? window.excludedYears : window.years;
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
    if (this.status?.window && this.server) {
      const prefix = this.showExclusions ? 'episode-exclusions' : 'episodes';
      this.completeness.export(this.server.source, { ...this.parameters(), format })
        .pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
          next: blob => {
            const link = document.createElement('a');
            link.href = URL.createObjectURL(blob);
            link.download = `${prefix}-${new Date().toISOString().slice(0, 10)}.${format}`;
            link.click();
            setTimeout(() => URL.revokeObjectURL(link.href), 1000);
          },
          error: err => this.detailError(err),
        });
      return;
    }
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
    if (this.status?.window) return this.readPage(true);
    if (this.showExclusions) this.exclusionsCardLimit += CARD_BATCH_SIZE;
    else this.resultsCardLimit += CARD_BATCH_SIZE;
  }

  private resultsPage = 1;
  private exclusionsPage = 1;
  get page(): number {
    return this.showExclusions ? this.exclusionsPage : this.resultsPage;
  }
  set page(page: number) {
    this.setPage(page);
  }

  searchResults(text: string): void {
    if (this.showExclusions) this.exclusionQuery = text;
    else this.query = text;
    this.setPage(1, !!text);
  }

  private setPage(page: number, typing = false): void {
    if (page === 1) {
      if (this.showExclusions) this.exclusionsCardLimit = CARD_BATCH_SIZE;
      else this.resultsCardLimit = CARD_BATCH_SIZE;
    }
    if (this.showExclusions) this.exclusionsPage = page;
    else this.resultsPage = page;
    this.readPage(false, false, typing);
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
    return this.status?.window?.total ?? this.visibleShows.length;
  }

  get visibleShows(): EpisodeTableShow[] {
    if (this.status?.window) return this.status.window.shows;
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
    if (this.status?.window) return this.status.window.exclusionLibraries;
    return [...new Set(this.excludedShows.flatMap(show => this.exclusionSources(show.library)))].sort();
  }

  get visibleExclusions(): EpisodeTableShow[] {
    if (this.status?.window) return this.status.window.shows;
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
    if (this.status?.window) return this.status.window.counts;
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
    if (this.showExclusions) {
      this.includeExcludedSpecials = include;
      this.page = 1;
      return;
    }
    this.includeSpecials = include;
    this.page = 1;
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
    this.readPage();
  }

  sortColumn(key: string): void {
    this.options.descending = this.options.sort === key && !this.options.descending;
    this.options.sort = key;
    this.page = 1;
  }

  goToPage(page: number, anchor?: HTMLElement): void {
    this.page = page;
    this.expansion.clear();
    anchor?.scrollIntoView({ block: 'start' });
  }

  orphansOnly = false;

  cleanOrphans(version: string): void {
    if (!this.server || this.scanning || this.loadingPage || this.saving) return;
    this.saving = true;
    this.completeness.cleanOrphans(this.server.source, version, this.exclusionQuery, this.includeExcludedSpecials)
      .pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
        next: () => {
          this.saving = false;
          this.readPage(false, true);
        },
        error: () => {
          this.saving = false;
          this.error = this.i18n.translate('cleanup.changed');
        },
      });
  }

  displayExclusions(show: boolean): void {
    this.showExclusions = show;
    this.readPage();
  }

  display = this.readDisplay();

  private readDisplay(): string {
    try { return localStorage.getItem('gaps-episodes-display') === 'cards' ? 'cards' : 'table'; }
    catch { return 'table'; }
  }

  setDisplay(mode: string): void {
    this.display = mode;
    this.readPage();
    try { localStorage.setItem('gaps-episodes-display', mode); } catch { /* Optional preference. */ }
  }

  hasExpandableShows(shows: EpisodeTableShow[]): boolean {
    return shows.some(show => !this.showExclusions || show.affectedSeasonCount > 0);
  }

  anyShowOpen(shows: EpisodeTableShow[]): boolean {
    return shows.some(show => (!this.showExclusions || show.affectedSeasonCount > 0)
      && this.expansion.has(show.tmdbId + '/' + show.library));
  }

  private readonly deferred = new WeakSet<EpisodeTableShow>();

  togglePageShows(shows: EpisodeTableShow[]): void {
    const collapse = this.anyShowOpen(shows);
    for (const show of shows) {
      if (this.showExclusions && !show.affectedSeasonCount) continue;
      const key = show.tmdbId + '/' + show.library;
      if (collapse) {
        this.expansion.delete(key);
        if (this.deferred.has(show)) show.seasons = [];
      } else {
        this.expansion.set(key, new Set());
      }
    }
    this.loadExpanded(shows);
  }

  toggleShow(key: string): void {
    const show = this.status?.window?.shows.find(s => s.tmdbId + '/' + s.library === key);
    if (!this.expansion.delete(key)) {
      this.expansion.set(key, new Set());
      if (show && !show.seasons.length) this.loadSeasons(show);
    } else if (show && this.deferred.has(show)) show.seasons = [];
  }

  toggleSeason(key: string, number: number): void {
    const seasons = this.expansion.get(key);
    if (!seasons) return;
    const show = this.status?.window?.shows.find(s => s.tmdbId + '/' + s.library === key);
    const season = show?.seasons.find(s => s.number === number);
    if (!seasons.delete(number)) {
      seasons.add(number);
      if (show && season && !season.episodes.length) this.loadEpisodes(show, season);
    } else if (show && season && this.deferred.has(show)) season.episodes = [];
  }

  seasonRows(show: IncompleteShow) {
    if (show.position || this.showExclusions) return show.seasons.map(season => ({
      season, episodes: season.episodes, count: season.visible ?? season.episodes.length,
    }));
    const all = this.episodeView === 'all' || !this.status?.result?.includesOwnedEpisodes;
    const owned = this.episodeView === 'owned';
    return show.seasons.map(season => ({
      season,
      episodes: all ? season.episodes : season.episodes.filter(episode => !!episode.owned === owned),
    })).filter(row => row.episodes.length > 0).map(row => ({ ...row, count: row.episodes.length }));
  }

  private suspendResults(): void {
    this.manualScan = true;
    this.reading?.unsubscribe();
    this.batchReading?.unsubscribe();
    this.details.unsubscribe();
    this.details = new Subscription();
  }

  scan(): void {
    if (!this.server || this.loading || this.scanning || this.saving || !this.selected.length) return;
    const server = this.server;
    this.error = '';
    this.stopped = false;
    if (this.status) this.status = { ...this.status, runId: undefined, progress: null, error: null };
    this.scanning = true;
    this.suspendResults();
    this.completeness.scan(server.source, [...this.selected]).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: () => this.watchStatus(server),
      error: error => this.reportError(error),
    });
  }

  stopScan(): void {
    const runId = this.status?.runId;
    if (!this.server || !runId || !this.scanning || this.stopping) return;
    this.stoppingRun = runId;
    this.stopping = true;
    this.error = '';
    this.completeness.cancel(this.server.source, runId).pipe(
      timeout(15000), takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      error: error => {
        if (this.status?.runId !== runId || !this.scanning) return;
        // A 409 means this run is no longer cancellable. The monitor will reconcile it.
        if (error.status === 409) return;
        this.stoppingRun = undefined;
        this.stopping = false;
        this.error = this.i18n.translate('scanControls.cancelFailed');
      },
    });
  }

  checkForUpdates(): void {
    if (!this.server || this.scanning || this.loading || this.saving || this.pendingAction) return;
    const server = this.server;
    this.completeness.summary(server.source).pipe(
      catchError(() => of(null)), takeUntilDestroyed(this.destroyRef),
    ).subscribe(state => {
      if (state && this.server === server && (state.scanning || state.completedAt !== this.previousAt)) this.refresh();
    });
  }

  refresh(): void {
    if (!this.server || this.loading || this.scanning || this.saving || this.loadingPage || this.pendingAction) return;
    this.error = '';
    this.loading = true;
    this.watchStatus(this.server);
  }

  exclude(show: IncompleteShow, season: number | null = null, episode: number | null = null): void {
    this.saveExclusion({ tmdbId: show.tmdbId, name: show.name, season, episode }, true);
  }

  private pendingSnapshot?: string;
  pendingAction: { exclusion: EpisodeExclusion; exclude: boolean; message: string } | null = null;

  saveExclusion(exclusion: EpisodeExclusion, exclude: boolean): void {
    if (!this.server || this.saving || this.loadingPage || this.scanning || this.pendingAction) return;
    const { tmdbId, season, episode } = exclusion;
    const grouped = this.status?.window?.shows.find(s => s.tmdbId === tmdbId);
    const libraryNames = grouped?.shared ?? (exclude
      ? (this.status?.result?.shows ?? []).filter(show => show.tmdbId === tmdbId).map(show => show.library)
      : this.exclusionSources(this.status?.exclusions.find(rule =>
        rule.tmdbId === tmdbId && rule.season === season && rule.episode === episode)?.library));
    const libraries = [...new Set(libraryNames.filter(Boolean))].sort();
    if (libraries.length > 1 || confirmationMode('episodes') !== 'off') {
      const scope = season == null ? '' : episode == null
        ? this.i18n.translate('tvCompleteness.seasonNumber', { number: season }) : this.episodeCode(season, episode);
      const name = [exclusion.name, scope].filter(Boolean).join(' · ');
      let message = this.i18n.translate(exclude ? 'confirmations.exclude' : 'recommended.confirmRestoreTitle', { name });
      if (libraries.length > 1) {
        message += ' ' + this.i18n.translate('confirmations.sharedLibraries', { libraries: libraries.join(', ') });
      }
      this.pendingSnapshot = this.status?.window?.snapshotId;
      this.pendingAction = { exclusion, exclude, message };
      return;
    }
    this.applyExclusion(exclusion, exclude);
  }


  confirmAction(): void {
    const action = this.pendingAction;
    this.pendingAction = null;
    if (action && this.pendingSnapshot !== this.status?.window?.snapshotId) {
      this.readPage(false, true);
      return;
    }
    if (action) this.applyExclusion(action.exclusion, action.exclude);
  }

  private applyExclusion(exclusion: EpisodeExclusion, exclude: boolean): void {
    if (!this.server || this.saving || this.scanning) return;
    this.saving = true;
    this.error = '';
    this.reading?.unsubscribe();
    const request = this.parameters();
    const update = this.status?.window
      ? this.completeness.setExclusion(this.server.source, exclusion, exclude, request)
      : this.completeness.setExclusion(this.server.source, exclusion, exclude);
    update.pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
        next: status => {
          const changed = JSON.stringify(request) !== JSON.stringify(this.parameters());
          this.applyStatus(status);
          if (changed) this.readPage();
          if (status.scanning && this.server) this.watchStatus(this.server);
        },
        error: error => {
          this.reportError(error);
          if (error.status === 409) this.readPage(false, true);
        },
      });
  }

  private watchStatus(server: ActiveServer): void {
    this.monitor?.unsubscribe();
    this.monitor = timer(0, 2000).pipe(
      exhaustMap(() => {
        const params = this.parameters(false);
        return this.completeness.status(server.source, { ...params, monitor: true }).pipe(
          retry({ count: 1, delay: error => {
            if (error.status === 409) return timer(0);
            throw error;
          } }),
          map(status => ({ status, params })),
        );
      }),
      takeWhile(({ status }) => status.scanning, true),
      takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: ({ status, params }) => {
        this.stopped = !!status.cancelledRunId && status.cancelledRunId === this.status?.runId;
        if (!status.scanning || status.runId !== this.stoppingRun) this.stoppingRun = undefined;
        this.stopping = !!status.cancelling || !!this.stoppingRun;
        if (this.error === this.i18n.translate('scanControls.cancelFailed') && !status.scanning) this.error = '';
        if (status.scanning && status.manual) {
          if (!this.manualScan) this.suspendResults();
          this.scanning = true;
          this.status = status;
          this.loading = false;
          return;
        }
        if (status.window && status.scanning && this.status?.window?.snapshotId === status.window.snapshotId) {
          this.scanning = true;
          this.status = { ...this.status, runId: status.runId, activeLibraries: status.activeLibraries, cancelling: status.cancelling,
            progress: status.progress, scanning: true };
          this.loading = false;
          return;
        }
        if (!this.selectionInitialized) {
          const available = [...new Set(this.libraries.map(library => library.title))];
          const draft = this.scanLibraries.read('episodes', server.source, server.server);
          this.selected = (draft ?? status.result?.libraries ?? available).filter(name => available.includes(name));
          this.selectionInitialized = true;
        }
        if (this.library && !status.result?.libraries.includes(this.library)) this.library = '';
        const changed = JSON.stringify(params) !== JSON.stringify(this.parameters(false));
        this.reading?.unsubscribe();
        this.applyStatus(status);
        if (changed) this.readPage();
      },
      error: error => this.reportError(error),
    });
  }

  private applyStatus(status: CompletenessStatus): void {
    if (this.error === this.pageFailure) this.error = '';
    this.pageFailure = '';
    this.nextPage.state = 'idle';
    this.status = status;
    this.previousAt = status.result?.completedAt;
    this.scanning = status.scanning;
    this.manualScan = false;
    this.loading = false;
    this.saving = false;
    this.details.unsubscribe();
    this.details = new Subscription();
    const window = status.window;
    if (window) {
      if (!window.years.map(String).includes(this.resultOptions.year)) this.resultOptions.year = '';
      if (!window.excludedYears.map(String).includes(this.exclusionOptions.year)) this.exclusionOptions.year = '';
      if (!window.exclusionLibraries.includes(this.exclusionLibrary)) this.exclusionLibrary = '';
      if (this.display === 'table') {
        if (this.showExclusions) this.exclusionsPage = window.page;
        else this.resultsPage = window.page;
      }
      this.loadExpanded(window.shows);
      return;
    }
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
    this.stopping = false;
    this.stoppingRun = undefined;
    this.manualScan = false;
    this.loading = false;
    this.saving = false;
  }

  private loadIncludeSpecials(): boolean {
    try { return localStorage.getItem(INCLUDE_SPECIALS_KEY) === 'true'; } catch { return false; }
  }
}
