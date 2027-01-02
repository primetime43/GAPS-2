import { confirmationMode } from '../../services/exclusion-confirmations';
import { collectionName } from '../../i18n/collection-name';
import { Component, OnInit, OnDestroy } from '@angular/core';
import { CARD_BATCH_SIZE } from '../result-pagination/card-loader.component';
import { PageRead } from '../result-pagination/page-read-retry';
import { ResultSearch } from '../result-pagination/result-search';
import { NavigationEnd, Router } from '@angular/router';
import { forkJoin, Observable, Subject, Subscription, timer } from 'rxjs';
import { catchError, filter, finalize, map, exhaustMap, takeUntil, timeout } from 'rxjs/operators';
import { of } from 'rxjs';
import { ActiveServer, ActiveServerService } from '../../services/active-server.service';
import { LibraryService } from '../../services/library.service';
import { MovieSnapshot, RecommendationService, ScanProgress } from '../../services/recommendation.service';
import { TvdbService, TvdbScanProgress, TvdbCustomList } from '../../services/tvdb.service';
import { Gap } from '../../models/recommendation.model';
import { MediaLibrary } from '../../models/media-server.model';
import { PreferencesService, MissingFilters, MissingSortKey, UserPreferences } from '../../services/preferences.service';
import { ExportService, ExportFormat } from '../../services/export.service';
import { RadarrService } from '../../services/radarr.service';
import { SonarrService } from '../../services/sonarr.service';
import { GapViewService, RatingSource, SortDirection } from '../../services/gap-view.service';
import { ImdbRatingsLoader } from '../../services/imdb-ratings-loader';
import { ScanHistoryService } from '../../services/scan-history.service';
import { ScanLibrarySelectionService } from '../../services/scan-library-selection.service';
import { TmdbService, TmdbGenre } from '../../services/tmdb/tmdb.service';
import { environment } from '../../../environments/environment';
import { I18nService } from '../../services/i18n.service';
import { DISCOVERY_SORT_OPTIONS } from '../discovery-header/discovery-header.component';

type MediaType = 'movie' | 'tv';
// "Downloaders" — the *arr integration a gap can be sent to. Movies → Radarr,
// TV → Sonarr; the active one always follows the current mediaType.
type Downloader = 'radarr' | 'sonarr';
type SendState = 'sending' | 'sent' | 'error';

interface BrowseItem {
  name: string;
  year: number | string;
  posterUrl: string | null;
  imdbId?: string;
  tmdbId?: number;
  tvdbId?: number | string;
}

interface GapGroup {
  name: string;
  gaps: Gap[];
  total?: number;
  eligible?: boolean;
  firstPosition?: number;
}

type TableSort = 'name' | 'year';

const MOVIE_SORT_HINTS: Record<TableSort, Record<SortDirection, string>> = {
  name: { asc: 'recommended.moviesAToZ', desc: 'recommended.moviesZToA' },
  year: { asc: 'recommended.moviesOldestFirst', desc: 'recommended.moviesNewestFirst' },
};

const TV_SORT_HINTS: Record<TableSort, Record<SortDirection, string>> = {
  name: { asc: 'recommended.titleAToZ', desc: 'recommended.titleZToA' },
  year: { asc: 'recommended.yearOldestFirst', desc: 'recommended.yearNewestFirst' },
};

interface GroupExclusion {
  request?: object;
  count?: number;
  name: string;
  ids: number[];
  excluded: boolean;
  context: string;
  library: string;
  individualRestore?: boolean;
  sharedLibraries?: string[];
}

interface CompletedScan {
  movie?: MovieSnapshot;
  libraries: string[];
  gaps: Gap[];
  totalOwned: number;
  routingLibraries: string[];
  completedAt: string | null;
  ratingFilterComplete: boolean;
  warning: string;
}

interface UnifiedProgress {
  label: string;
  unit: string;
  processed: number;
  total: number;
  currentLabel: string; // sub-line ("Checking: <title>")
  groupsFound: number;
  groupsLabel: string;  // "collections found" | "franchises found"
}

const RESULT_VIEW_KEYS: Record<MediaType, string> = {
  movie: 'gaps-missing-movies-result-view',
  tv: 'gaps-missing-tv-result-view',
};
type ResultView = 'cards' | 'table';

// Per-integration behavior for the generic "send to *arr" plumbing.
interface DownloaderDef {
  label: string;
  addHint: string;
  getConfig: () => Observable<any>;
  ownedKeys: () => Observable<string[]>;
  add: (gap: Gap) => Observable<any>;
  eligible: (gap: Gap) => boolean;
}

@Component({
  host: { '(input)': 'resultSearch.commit($event)', '(keydown.enter)': 'resultSearch.commit($event)' },
    selector: 'app-recommended',
    templateUrl: './recommended.component.html',
    styleUrls: ['./recommended.component.scss'],
    standalone: false
})
export class RecommendedComponent implements OnInit, OnDestroy {
  // Movies vs TV shows — swaps the data source for the whole view.
  mediaType: MediaType = 'movie';
  customTvLists: TvdbCustomList[] = [];
  selectedTvListId: number | null = null;
  hasOfficialTvList: boolean | null = null;

  get selectedTvList(): TvdbCustomList | undefined {
    return this.customTvLists.find(list => list.id === this.selectedTvListId);
  }

  libraries: MediaLibrary[] = [];
  // The libraries to browse + scan + count as owned (single source of truth).
  selectedLibraries: string[] = [];
  items: BrowseItem[] = [];
  itemFilter = '';
  // The saved future-release filter remains relevant to movie results.
  view: 'all' | 'owned' | 'missing' = 'all';
  showFuture = true;
  // Reversible movie result filters; zero means no minimum.
  minRating = 0;
  minVoteCount = 0;
  ratingHiddenCount = 0;
  ratingFilterComplete = true;

  get ratingFilterActive(): boolean {
    return this.mediaType === 'movie' && (this.minRating > 0 || this.minVoteCount > 0);
  }
  // Scan options stay out of the primary scan flow.
  showAdvanced = false;
  itemsPerPage = 50;
  currentPage = 1;
  searchFilter = '';
  resultLibrary = '';
  seriesYear = '';
  seriesGroup = '';
  seriesYears: string[] = [];
  seriesGroups: string[] = [];
  private readonly resultViews: Record<MediaType, ResultView> = {
    movie: this.loadResultView('movie'),
    tv: this.loadResultView('tv'),
  };
  private readonly toggledGroups: Record<ResultView, Record<MediaType, Set<string>>> = {
    cards: { movie: new Set(), tv: new Set() },
    table: { movie: new Set(), tv: new Set() },
  };
  tvResultCount = 0;
  posterPrefetch = false;
  private posterPrefetchTimer?: ReturnType<typeof setTimeout>;
  private posterPrefetchGeneration = 0;
  private prefetchImages = new Set<HTMLImageElement>();

  // Where movie poster/title clicks go. IMDb links route through the backend,
  // which resolves the IMDb ID lazily. TV always links to TheTVDB.
  externalLinkProvider: 'tmdb' | 'imdb' = 'tmdb';

  // Show IMDb/TMDB rating badges on cards, per provider (default from prefs,
  // live-toggleable from the Filters menu).
  showImdbRatings = false;
  showTmdbRatings = true;
  readonly imdbRatings = new ImdbRatingsLoader(this.gapView);
  private imdbGaps: Gap[] | null = null;
  get loadingImdbRatings(): boolean { return this.imdbRatings.loading; }
  get imdbRatingsLoaded(): boolean { return this.imdbRatings.loaded; }
  ratingSource: RatingSource = 'tmdb';

  readonly sortOptions = [
    ...DISCOVERY_SORT_OPTIONS,
    { value: 'missingCount', label: 'discovery.sort.missingCount' },
  ];
  sortBy: MissingSortKey = 'default';
  sortDirection?: SortDirection;
  private readonly missingCountsByGroup = new Map<string, number>();
  genreFilter: number | null = null;
  // True once preferences have been loaded and applied; gates saveMissingFilters
  // so early/initial state changes don't clobber the persisted filters.
  private filtersLoaded = false;
  genres: TmdbGenre[] = [];
  availableGenres: TmdbGenre[] = [];

  // Memoized browse-item filter. `items` is only ever reassigned (never mutated
  // in place), so caching against its reference + the query lets us skip the
  // O(n) filter on every change-detection cycle, recomputing only when the item
  // set or filter text actually changes. pagedItems/totalPages stay getters —
  // once filteredItems is cached they're just a slice/count and cost nothing.
  private _filteredItemsRef: BrowseItem[] | null = null;
  private _filteredItemsQuery: string | null = null;
  private _filteredItemsCache: BrowseItem[] = [];

  get filteredItems(): BrowseItem[] {
    const query = this.itemFilter.trim().toLowerCase();
    if (this.items !== this._filteredItemsRef || query !== this._filteredItemsQuery) {
      this._filteredItemsRef = this.items;
      this._filteredItemsQuery = query;
      this._filteredItemsCache = query
        ? this.items.filter(m => m.name.toLowerCase().includes(query))
        : this.items;
    }
    return this._filteredItemsCache;
  }

  get pagedItems(): BrowseItem[] {
    const start = (this.currentPage - 1) * this.itemsPerPage;
    return this.filteredItems.slice(start, start + this.itemsPerPage);
  }

  get totalPages(): number {
    return Math.ceil(this.filteredItems.length / this.itemsPerPage);
  }

  // trackBy helpers so large *ngFor lists reuse DOM nodes instead of re-creating
  // every card each change-detection cycle.
  trackByBrowseItem(_index: number, item: BrowseItem): string | number {
    return item.tmdbId ?? `${item.name}|${item.year}`;
  }

  trackByResultGroup(_index: number, group: GapGroup): string | number {
    return group.firstPosition ?? group.name;
  }

  trackByGapId(_index: number, gap: Gap): number {
    return gap.id;
  }

  get resultLibraries(): string[] {
    if (this.movie) return this.movieLibraries;
    const names = new Set(this.allGaps.flatMap(gap => gap.libraries || []));
    // Keep zero-result libraries selectable when the scan has library attribution.
    if (this.mediaType === 'tv' && this.scanMode && names.size) {
      for (const library of this.savedScanInfo?.libraries ?? this.lastCheckedLibraries) names.add(library);
    }
    return [...names].sort();
  }

  get resultView(): ResultView {
    return this.resultViews[this.mediaType];
  }

  set resultView(view: ResultView) {
    this.resultViews[this.mediaType] = view;
  }

  setResultView(view: ResultView): void {
    this.resultView = view;
    if (this.movie) {
      // Attach the intersection observer only after the first card page arrives.
      this.moviePage = 0;
      this.readMovies();
    }
    try { localStorage.setItem(RESULT_VIEW_KEYS[this.mediaType], view); } catch { /* storage can be disabled */ }
  }

  onPosterError(event: Event, gap: Gap): void {
    const image = event.target as HTMLImageElement;
    const attempts = Number(image.dataset['retry'] || 0);
    if (attempts >= 2 || !gap.posterUrl) {
      gap.posterUrl = null;
      return;
    }
    image.dataset['retry'] = String(attempts + 1);
    const separator = gap.posterUrl.includes('?') ? '&' : '?';
    setTimeout(() => image.src = `${gap.posterUrl}${separator}retry=${attempts + 1}`, 250 * (attempts + 1));
  }

  onPosterLoad(event: Event): void {
    delete (event.target as HTMLImageElement).dataset['retry'];
  }

  // Memoized windowed view of filteredGroups capped at renderLimit cards.
  // filteredGroups is only ever reassigned, so a reference + limit check lets us
  // skip recomputing the window every change-detection cycle.
  private sortedTableGroups: GapGroup[] = [];
  private _visibleRef: GapGroup[] | null = null;
  private _visibleLimit = -1;
  private _visibleOffset = -1;
  private _visibleGroups: GapGroup[] = [];
  private _hasMore = false;

  private get orderedGroups(): GapGroup[] {
    return this.resultView === 'table' && this.filteredGroups.length && this.sortedTableGroups.length
      ? this.sortedTableGroups : this.filteredGroups;
  }

  get visibleGroups(): GapGroup[] {
    if (this.movie) return this.filteredGroups;
    const table = this.resultView === 'table';
    const groups = this.orderedGroups;
    const offset = table ? (this.tablePage - 1) * this.tablePageSize : 0;
    const limit = offset + (table ? this.tablePageSize : this.renderLimit);
    if (groups !== this._visibleRef || offset !== this._visibleOffset || limit !== this._visibleLimit) {
      this._visibleRef = groups;
      this._visibleOffset = offset;
      this._visibleLimit = limit;
      const out: GapGroup[] = [];
      let start = 0;
      for (const group of groups) {
        if (start >= limit) break;
        const end = start + group.gaps.length;
        if (end > offset) {
          const from = Math.max(0, offset - start);
          const to = Math.min(group.gaps.length, limit - start);
          const gaps = from === 0 && to === group.gaps.length ? group.gaps : group.gaps.slice(from, to);
          out.push(gaps === group.gaps ? group : { ...group, gaps });
        }
        start = end;
      }
      this._visibleGroups = out;
      this._hasMore = limit < this.resultEntryCount;
    }
    return this._visibleGroups;
  }

  get globalTableSort(): boolean {
    return this.resultView === 'table' && this.sortsIndividualTitles(this.sortBy);
  }

  private sortsIndividualTitles(sort: MissingSortKey): boolean {
    return sort === 'name' || sort === 'year'
      || (this.mediaType === 'movie' && (sort === 'rating' || sort === 'votes'));
  }

  get hasMoreToRender(): boolean {
    if (this.resultView === 'table') return false;
    if (this.movie) return this.moviePage > 0 && this.moviePage * CARD_BATCH_SIZE < this.resultEntryCount;
    this.visibleGroups;  // ensure the window (and _hasMore) is current
    return this._hasMore;
  }

  /** Reveal the next chunk of gap cards. */
  loadMore(): void {
    if (this.movie) {
      if (!this.fetchingMovies && this.hasMoreToRender) this.readMovies(true);
      return;
    }
    this.renderLimit += CARD_BATCH_SIZE;
  }

  // All gaps from backend (normalized; always includes owned)
  allGaps: Gap[] = [];
  collectionGroups: GapGroup[] = [];
  filteredGroups: GapGroup[] = [];
  // Progressive rendering: only this many gap cards are in the DOM at once,
  // grown on scroll (IntersectionObserver) or via the "Show more" button, so a
  // large result set doesn't render thousands of nodes up front. Reset on every
  // applyFilter (new scan / filter change).
  renderLimit = CARD_BATCH_SIZE;
  readonly tablePageSize = 50;
  private resultTablePage = 1;
  private exclusionTablePage = 1;
  get tablePage(): number {
    return this.showExclusions ? this.exclusionTablePage : this.resultTablePage;
  }
  set tablePage(page: number) {
    this.storeTablePage(page);
    if (this.movie) this.readMovies();
  }
  private storeTablePage(page: number) {
    if (this.showExclusions) this.exclusionTablePage = page;
    else this.resultTablePage = page;
  }
  resultEntryCount = 0;
  // Ignored items (TMDB ids for movies, TheTVDB ids for shows — reloaded on toggle)
  ignoredIds: Set<number> = new Set();
  pendingIgnoreGap: Gap | null = null;
  pendingGroupExclusion: GroupExclusion | null = null;
  groupExclusionSaving = false;
  showExclusions = false;
  exclusionCount = 0;
  selectedItem: BrowseItem | null = null;
  scanMode = false;
  crossCheckLibraries: string[] = [];

  // Media server source
  activeSource: 'plex' | 'jellyfin' | 'emby' = 'plex';
  activeServerName = '';
  downloaderLibraries: string[] = [];

  // Selected metadata-provider availability (TV mode)
  tvdbEnabled = false;
  tvProvider: 'tvdb' | 'tmdb' = 'tvdb';
  private configuredTvProvider: 'tvdb' | 'tmdb' = 'tvdb';
  private viewingSavedScan = false;

  // UI
  loading = true;
  loadingItems = false;
  loadingGaps = false;
  hasServer = false;
  errorMessage = '';
  totalOwned = 0;
  ownedCount = 0;
  missingCount = 0;

  // Scan progress (normalized across movie/TV scans)
  scanProgress: UnifiedProgress | null = null;
  refreshing = false;
  stopping = false;
  stopped = false;

  checkForUpdates(): void {
    if (!this.scanMode || this.viewingSavedScan || this.pendingIgnoreGap || this.pendingGroupExclusion) return;
    const summary = this.mediaType === 'tv' ? this.tvdb.getScanStatus(this.tvProvider) : this.recommendationService.getScanStatus();
    summary.pipe(takeUntil(this.resultsChanged$), takeUntil(this.destroy$), catchError(() => of(null))).subscribe(state => {
      if (state?.status === 'done' && state.completed_at !== this.lastCheckedAt &&
          !this.pendingIgnoreGap && !this.pendingGroupExclusion) this.refreshResults();
    });
  }

  get scanningLibrary(): boolean {
    return this.loadingGaps && this.scanMode && !this.viewingSavedScan;
  }

  refreshResults(): void {
    if (this.refreshing || this.loadingGaps || this.loadingItems || this.fetchingMovies ||
        this.selectedItem || this.groupExclusionSaving) return;
    if (this.savedMovieId) {
      this.loadSavedScan(this.savedMovieId);
      return;
    }
    this.stopped = false;
    this.refreshing = true;
    this.errorMessage = '';
    this.getScanProgress(true).pipe(
      takeUntil(this.resultsChanged$), takeUntil(this.destroy$),
      finalize(() => this.refreshing = false),
    ).subscribe({
      next: progress => {
        if (progress.status !== 'done') {
          this.errorMessage = this.i18n.translate('recommended.scanNeeded');
          return;
        }
        const same = this.movie && this.movie.snapshotId === (progress as MovieSnapshot).snapshotId;
        if (!same) this.downloaderLibraries = [];
        this.rememberScanProgress(progress, progress.libraries || []);
        if (same) this.applyFilter(false);
        else this.restoreCompletedScan();
      },
      error: () => this.errorMessage = this.i18n.translate('recommended.latestScanError'),
    });
  }
  freshScanActive = false;
  incrementalActive = false;
  showFreshScanConfirm = false;

  // Radarr (movies) / Sonarr (TV) send state, keyed by downloader.
  private downloaders: Record<Downloader, {
    enabled: boolean;
    status: Map<string, SendState>;
    errors: Map<string, string>;
  }> = {
    radarr: { enabled: false, status: new Map(), errors: new Map() },
    sonarr: { enabled: false, status: new Map(), errors: new Map() },
  };

  private readonly completedScans = new Map<string, CompletedScan>();
  private defaultLibrary = '';
  private initializedScanContext = '';

  private get completedScan(): CompletedScan | undefined {
    return this.completedScans.get(this.scanContextKey());
  }

  get hasCompletedScan(): boolean {
    return !!this.completedScan;
  }

  get scanWarning(): string {
    if (this.loadingGaps || !this.scanMode) return '';
    return (this.viewingSavedScan ? this.savedScanInfo?.warning : this.completedScan?.warning) || '';
  }

  get canQuickUpdate(): boolean {
    const previous = this.completedScan;
    return this.mediaType === 'movie' && !!previous
      && this.scanKey(previous.libraries) === this.scanKey(this.selectedLibraries);
  }

  get lastCheckedAt(): string | null {
    return this.completedScan?.completedAt ?? null;
  }

  get lastCheckedLibraries(): string[] {
    return this.completedScan?.libraries ?? [];
  }

  get freshScanMessage(): string {
    const provider = this.mediaType === 'tv' && this.tvProvider === 'tvdb' ? 'TheTVDB' : 'TMDB';
    return this.i18n.translate(
      this.mediaType === 'tv' ? 'recommended.fullRescanTvMessage' : 'recommended.fullRescanMovieMessage',
      { provider },
    );
  }

  get resultsTitle(): string {
    if (this.showExclusions) return this.i18n.translate('tvCompleteness.exclusions');
    if (this.selectedItem) {
      const key = this.mediaType === 'movie'
        ? 'recommended.collectionFor'
        : this.tvProvider === 'tmdb' ? 'recommended.recommendationsFor' : 'recommended.franchiseFor';
      return this.i18n.translate(key, {
        title: this.selectedItem.name,
        year: this.selectedItem.year,
      });
    }
    return this.i18n.translate(
      this.mediaType === 'tv' ? 'recommended.foundMissingShows' : 'recommended.foundMissingMovies',
      { count: this.missingCount },
    );
  }

  browseItemAriaLabel(item: BrowseItem): string {
    const key = this.mediaType === 'movie'
      ? 'recommended.checkCollectionAria'
      : this.tvProvider === 'tmdb' ? 'recommended.checkRecommendationsAria' : 'recommended.checkFranchiseAria';
    return this.i18n.translate(key, { title: item.name });
  }

  get scanDisabled(): boolean {
    return !this.selectedLibraries.length || this.loadingItems || this.loadingGaps || this.refreshing;
  }

  runPrimaryScan(): void {
    if (this.scanDisabled) return;
    this.showAdvanced = false;
    if (this.canQuickUpdate) this.updateScan();
    else this.scanLibrary();
  }

  showScanResults(): void {
    this.restoreConfiguredTvProvider();
    this.clearResults();
    this.restoreCompletedScan();
  }

  browseLibrary(): void {
    this.restoreConfiguredTvProvider();
    this.clearResults();
    // Dashboard and history links can open results without loading the library.
    if (!this.items.length && !this.loadingItems) this.loadItems();
  }
  private pollSub: Subscription | null = null;
  private destroy$ = new Subject<void>();
  private itemsChanged$ = new Subject<void>();
  private resultsChanged$ = new Subject<void>();
  private mediaChanged$ = new Subject<void>();

  private cancelResultRequests(resetTvLists = true): void {
    this.stopped = false;
    this.useMovie();
    this.groupExclusionSaving = false;
    this.pendingIgnoreGap = null;
    this.pendingGroupExclusion = null;
    this._visibleRef = null;
    this.imdbRatings.reset();
    this.imdbGaps = null;
    this.cancelPosterPrefetch();
    this.resultsChanged$.next();
    this.stopPolling();
    this.loadingGaps = false;
    if (resetTvLists) {
      this.customTvLists = [];
      this.selectedTvListId = null;
      this.hasOfficialTvList = null;
    }
  }

  // Reopening a saved scan (from the Scan History page): the id to load once the
  // server context is ready, and the banner info shown while viewing it.
  private pendingSavedScanId: string | null = null;
  savedScanInfo: { timestamp: string; libraries: string[]; warning?: string } | null = null;

  constructor(
    private activeServerService: ActiveServerService,
    private libraryService: LibraryService,
    private recommendationService: RecommendationService,
    private tvdb: TvdbService,
    private preferencesService: PreferencesService,
    private exportService: ExportService,
    private radarrService: RadarrService,
    private sonarrService: SonarrService,
    private gapView: GapViewService,
    private tmdbService: TmdbService,
    private scanHistoryService: ScanHistoryService,
    readonly i18n: I18nService,
    private router: Router,
    private scanLibraries: ScanLibrarySelectionService,
  ) {}

  ngOnInit(): void {
    this.tmdbService.getGenres().pipe(catchError(() => of([] as TmdbGenre[]))).subscribe(g => {
      this.genres = g;
      this.availableGenres = this.movie
        ? this.genres.filter(g => this.movieGenres.includes(g.id)).sort((a, b) => a.name.localeCompare(b.name))
        : this.gapView.availableGenres(this.allGaps, this.genres);
    });
    this.captureSavedScanParam();
    this.loadContext(true);

    // This route is reused (ReusableRouteStrategy), so navigating back into
    // /recommended?scan=<id> doesn't re-run ngOnInit — re-read the param here too.
    // NavigationEnd may already have fired before ngOnInit.
    const initialNavigationId = this.router.currentNavigation()?.id;
    this.router.events.pipe(
      filter((e): e is NavigationEnd => e instanceof NavigationEnd),
      filter(e => e.urlAfterRedirects.split(/[?#]/)[0] === '/recommended'),
      filter(e => e.id !== initialNavigationId),
      takeUntil(this.destroy$),
    ).subscribe(() => {
      this.captureSavedScanParam();
      this.loadContext(false);
    });
  }

  /** Stash a `?scan=<id>&type=<movie|tv>` request to reopen a saved scan once the
   * server context is ready (see finishInitialization). Read from the live URL so
   * it works whether or not the route component was reused. */
  private captureSavedScanParam(): void {
    const qp = this.router.parseUrl(this.router.url).queryParams || {};
    this.pendingLatestScan = qp['latest'] === '1';
    if (this.pendingLatestScan) {
      // A dashboard link must replace a reused view's old results without
      // cancelling a movie or TV scan that is still running on the server.
      this.cancelResultRequests();
      this.stopPolling();
      this.itemsChanged$.next();
      this.mediaChanged$.next();
      this.mediaType = qp['type'] === 'tv' ? 'tv' : 'movie';
      this.pendingSavedScanId = null;
      this.pendingIgnoreGap = null;
      this.selectedItem = null;
      this.selectedLibraries = [];
      this.items = [];
      this.loadingItems = false;
      this.allGaps = [];
      this.collectionGroups = [];
      this.filteredGroups = [];
      this.scanProgress = null;
      this.savedScanInfo = null;
      this.scanMode = false;
      this.errorMessage = '';
      this.searchFilter = '';
      this.resultLibrary = '';
      this.seriesYear = '';
      this.seriesGroup = '';
      this.downloaderLibraries = [];
      return;
    }
    const scanId = qp['scan'];
    const type = qp['type'];
    if (scanId) {
      this.pendingSavedScanId = scanId;
      if (type === 'tv' || type === 'movie') this.mediaType = type;
    } else if (type === 'tv' || type === 'movie') {
      if (this.hasServer) this.setMediaType(type, false);
      else this.mediaType = type;
    }
  }

  private pendingLatestScan = false;

  private loadLatestScan(): void {
    this.initializedScanContext = this.scanContextKey();
    this.loadingGaps = true;
    this.scanMode = true;
    this.view = 'missing';
    this.genreFilter = null;
    this.getScanProgress().pipe(takeUntil(this.resultsChanged$), takeUntil(this.destroy$)).subscribe({
      next: progress => {
        this.restoreLibrarySelection(progress.libraries || []);
        // Progress has no server identity, so do not infer downloader mappings.
        this.downloaderLibraries = [];
        if (progress.status === 'scanning') {
          this.scanProgress = this.normalizeProgress(progress);
          this.startPolling(progress.libraries || []);
          return;
        }
        this.loadingGaps = false;
        if (progress.status === 'done') {
          this.rememberScanProgress(progress, progress.libraries || []);
          this.restoreCompletedScan();
        } else {
          this.scanMode = false;
          const message = progress.status === 'error' ? (progress.error || this.i18n.translate('recommended.scanFailed'))
            : progress.status === 'cancelled' ? this.i18n.translate('recommended.scanCancelled') : this.i18n.translate('recommended.scanNeeded');
          this.loadCompletedResults(message);
        }
      },
      error: () => {
        this.loadingGaps = false;
        this.scanMode = false;
        this.errorMessage = this.i18n.translate('recommended.latestScanError');
      },
    });
  }

  ngOnDestroy(): void {
    this.imdbRatings.reset();
    this.cancelPosterPrefetch();
    this.stopPolling();
    this.destroy$.next();
    this.destroy$.complete();
  }

  setMediaType(type: MediaType, loadResults = true): void {
    if (this.mediaType === type) return;
    this.viewingSavedScan = false;
    this.tvProvider = this.configuredTvProvider;
    this.cancelResultRequests();
    this.itemsChanged$.next();
    this.mediaChanged$.next();
    this.mediaType = type;
    this.showExclusions = false;
    this.resultTablePage = this.exclusionTablePage = 1;
    this.showAdvanced = false;
    this.showFreshScanConfirm = false;
    this.downloaderLibraries = [];
    this.pendingIgnoreGap = null;
    this.savedScanInfo = null;
    this.stopPolling();
    this.selectedLibraries = [];
    this.items = [];
    this.itemFilter = '';
    this.currentPage = 1;
    this.allGaps = [];
    this.collectionGroups = [];
    this.filteredGroups = [];
    this.selectedItem = null;
    this.scanMode = false;
    this.scanProgress = null;
    this.loadingGaps = false;
    this.loadingItems = false;
    this.searchFilter = '';
    this.resultLibrary = '';
    this.seriesYear = '';
    this.seriesGroup = '';
    this.errorMessage = '';
    // The genre filter is movie-only; clear it so it can't hide all TV results.
    this.genreFilter = null;
    this.availableGenres = [];
    // Keep the remembered filters in step with the cleared genre.
    this.saveMissingFilters();
    this.applyLibraryFilter();
    if (loadResults) {
      this.loadIgnored();
      if (this.hasServer) this.loadCompletedResults();
    }
  }

  private isTvLibrary(lib: MediaLibrary): boolean {
    return lib.type === 'show' || lib.type === 'tvshows';
  }

  // -- Context / init --

  private contextLoad?: Subscription;

  private loadContext(autoSelectLibrary: boolean): void {
    this.contextLoad?.unsubscribe();
    this.downloaderStatusRequested.clear();
    this.contextLoad = forkJoin({
      cfg: this.tvdb.getConfig().pipe(catchError(() => of(null))),
      prefs: this.preferencesService.load().pipe(catchError(() => of(null))),
      active: this.activeServerService.getActive(),
    }).pipe(takeUntil(this.destroy$)).subscribe(({ cfg, prefs, active }) => {
      this.tvdbEnabled = !!(cfg && (cfg.selected_enabled ?? cfg.enabled));
      this.setConfiguredTvProvider(prefs?.tvMetadataProvider ?? cfg?.provider ?? this.configuredTvProvider);
      if (prefs) {
        this.itemsPerPage = prefs.moviesPerPage || 50;
        this.view = prefs.hideOwnedByDefault ? 'missing' : 'all';
        this.showFuture = !prefs.hideFutureReleasesByDefault;
        this.posterPrefetch = prefs.posterPrefetch || false;
        // Seed from legacy thresholds once; result filters are saved separately
        // so browsing doesn't alter scheduled notification preferences.
        this.minRating = prefs.qualityFilterEnabled ? (prefs.minRating || 0) : 0;
        this.minVoteCount = prefs.qualityFilterEnabled ? (prefs.minVoteCount || 0) : 0;
        this.externalLinkProvider = prefs.externalLinkProvider || 'tmdb';
        this.showImdbRatings = !!prefs.showImdbRatings;
        this.showTmdbRatings = prefs.showTmdbRatings !== false;
        this.ratingSource = prefs.ratingSource === 'imdb' ? 'imdb' : 'tmdb';
        // Remembered Missing-view filters override the seeded defaults above.
        const mf = prefs.missingFilters;
        if (mf) {
          this.minRating = mf.minRating ?? this.minRating;
          this.minVoteCount = mf.minVoteCount ?? this.minVoteCount;
          if (mf.view) this.view = mf.view;
          if (mf.sortBy) this.sortBy = mf.sortBy === 'popularity' ? 'votes' : mf.sortBy;
          this.sortDirection = mf.sortDirection === 'asc' || mf.sortDirection === 'desc' ? mf.sortDirection : undefined;
          this.genreFilter = this.mediaType === 'movie' ? (mf.genreFilter ?? null) : null;
          if (typeof mf.showFuture === 'boolean') this.showFuture = mf.showFuture;
        }
      }
      // Enable persistence only after the initial state is applied, so the
      // assignments above don't trigger a save that overwrites the saved value.
      this.filtersLoaded = true;
      this.loadIgnored();
      this.applyActiveServer(active, prefs, autoSelectLibrary);
    });
  }

  private ignoredRequest = 0;

  private loadIgnored(): void {
    const request = ++this.ignoredRequest;
    const mediaType = this.mediaType;
    const provider = this.tvProvider;
    this.ignoredIds = new Set();
    const src$ = mediaType === 'tv' ? this.tvdb.getIgnored(provider) : this.recommendationService.getIgnored();
    src$.pipe(catchError(() => of([])), takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe(ids => {
      if (request !== this.ignoredRequest || this.mediaType !== mediaType
          || (mediaType === 'tv' && this.tvProvider !== provider)) return;
      this.ignoredIds = new Set(ids);
      this.applyFilter();
    });
  }

  private setConfiguredTvProvider(provider: 'tvdb' | 'tmdb'): void {
    this.configuredTvProvider = provider;
    if (!this.viewingSavedScan) this.tvProvider = provider;
  }

  private restoreConfiguredTvProvider(): void {
    this.viewingSavedScan = false;
    if (this.tvProvider === this.configuredTvProvider) return;
    this.tvProvider = this.configuredTvProvider;
    if (this.mediaType === 'tv') this.loadIgnored();
  }

  private allServerLibraries: MediaLibrary[] = [];

  private applyActiveServer(active: ActiveServer | null, prefs: UserPreferences | null, autoSelectLibrary: boolean): void {
    if (active) {
      this.hasServer = true;
      this.activeSource = active.source;
      this.activeServerName = active.server;
      this.allServerLibraries = active.libraries;
      this.applyLibraryFilter();
      this.finishInitialization(prefs, autoSelectLibrary);
    } else {
      this.hasServer = false;
      this.activeServerName = '';
      this.allServerLibraries = [];
      this.libraries = [];
      this.loading = false;
    }
  }

  private applyLibraryFilter(): void {
    this.libraries = this.allServerLibraries.filter(lib =>
      this.mediaType === 'tv' ? this.isTvLibrary(lib) : lib.type === 'movie'
    );
  }

  private finishInitialization(prefs: any, autoSelectLibrary: boolean): void {
    this.defaultLibrary = prefs?.defaultLibrary ?? '';
    if (this.pendingLatestScan) {
      this.pendingLatestScan = false;
      this.loading = false;
      this.loadLatestScan();
      return;
    }
    // A saved scan was requested (Scan History → Missing view). Load it instead
    // of the normal last-scan restore, regardless of autoSelectLibrary.
    if (this.pendingSavedScanId) {
      const id = this.pendingSavedScanId;
      this.pendingSavedScanId = null;
      this.loadSavedScan(id);
      this.loading = false;
      return;
    }

    if (this.scanProgress || this.selectedItem) {
      this.loading = false;
      return;
    }

    if (!autoSelectLibrary && this.initializedScanContext === this.scanContextKey()) {
      this.loading = false;
      return;
    }
    this.clearResults();
    this.itemsChanged$.next();
    this.items = [];
    this.loadCompletedResults();
  }

  private loadCompletedResults(noResultsMessage = ''): void {
    this.initializedScanContext = this.scanContextKey();
    this.restoreLibrarySelection(this.lastCheckedLibraries);
    if (this.hasCompletedScan) this.restoreCompletedScan();
    this.getScanProgress(true).pipe(
      catchError(() => of(null)),
      takeUntil(this.resultsChanged$),
      takeUntil(this.destroy$),
    ).subscribe(progress => {
      if (progress?.status === 'done') {
        if (!this.hasCompletedScan || progress.completed_at !== this.lastCheckedAt
            || (progress as ScanProgress).snapshotId !== this.completedScan?.movie?.snapshotId) {
          // Restored scans lack server identity. Keep downloader auto-routing off.
          this.downloaderLibraries = [];
          this.rememberScanProgress(progress, progress.libraries || []);
        }
        this.restoreLibrarySelection(this.lastCheckedLibraries);
        this.restoreCompletedScan();
      } else if (!this.hasCompletedScan) {
        this.loadItems();
        this.errorMessage = noResultsMessage;
      }
      this.loading = false;
    });
  }

  private restoreLibrarySelection(fallback: string[]): void {
    const available = new Set(this.libraries.map(library => library.title));
    const draft = this.scanLibraries.read(this.mediaType, this.activeSource, this.activeServerName);
    const previous = fallback.filter(library => available.has(library));
    this.selectedLibraries = draft === null
      ? (previous.length ? previous : (available.has(this.defaultLibrary) ? [this.defaultLibrary] : []))
      : draft.filter(library => available.has(library));
  }

  private getScanProgress(completed = false): Observable<ScanProgress | TvdbScanProgress> {
    return this.mediaType === 'tv'
      ? this.tvdb.getScanProgress(this.tvProvider, completed)
      : this.recommendationService.getScanProgress(completed);
  }

  private rememberScanProgress(progress: ScanProgress | TvdbScanProgress, libraries: string[]): void {
    this.cacheCompletedScan(libraries, this.normalizeGaps(progress.gaps || []), progress.total_owned,
      progress.completed_at, this.mediaType === 'tv' || !!(progress as ScanProgress).rating_filter_complete,
      progress.scan_warning, progress as MovieSnapshot);
  }

  /**
   * Reopen a saved scan (from Scan History) in the results view, like a manual
   * scan. The backend rehydrates the stored gaps with posters/ratings from cache
   * and returns them in the live-scan shape, so normalizeGaps/applyFilter render
   * them through the same path. Note the saved set is missing-only (owned titles
   * aren't stored), so the Owned toggle reads 0.
   */
  private loadSavedScan(id: string): void {
    this.viewingSavedScan = true;
    this.stopPolling();
    this.scanProgress = null;
    this.cancelResultRequests();
    this.itemsChanged$.next();
    this.items = [];
    this.loadingItems = false;
    this.scanMode = true;
    this.selectedItem = null;
    this.loadingGaps = true;
    this.allGaps = [];
    this.collectionGroups = [];
    this.filteredGroups = [];
    this.errorMessage = '';

    this.scanHistoryService.getGaps(id).pipe(takeUntil(this.resultsChanged$), takeUntil(this.destroy$)).subscribe({
      next: (resp) => {
        let reloadIgnored = false;
        if ((resp.mediaType === 'tv' || resp.mediaType === 'movie') && resp.mediaType !== this.mediaType) {
          this.mediaType = resp.mediaType;
          this.mediaChanged$.next();
          this.pendingIgnoreGap = null;
          this.applyLibraryFilter();
          reloadIgnored = true;
        }
        if (resp.mediaType === 'tv' && resp.provider && resp.provider !== this.tvProvider) {
          this.tvProvider = resp.provider;
          reloadIgnored = true;
        }
        if (reloadIgnored) this.loadIgnored();
        this.initializedScanContext = this.scanContextKey();
        this.restoreLibrarySelection(this.hasCompletedScan ? this.lastCheckedLibraries : resp.libraries || []);
        this.savedScanInfo = { timestamp: resp.timestamp, libraries: resp.libraries || [], warning: resp.scan_warning };
        this.ratingFilterComplete = this.mediaType === 'tv' || !!resp.rating_filter_complete;
        this.downloaderLibraries = [];
        if (this.mediaType === 'tv') this.genreFilter = null;
        this.useMovie(resp, id);
        this.allGaps = this.normalizeGaps(resp.gaps || []);
        this.totalOwned = resp.totalOwned || 0;
        this.applyFilter();
        this.loadingGaps = false;
      },
      error: (err) => {
        this.errorMessage = err?.error?.error || this.i18n.translate('recommended.savedScanError');
        this.loadingGaps = false;
        this.scanMode = false;
        this.savedScanInfo = null;
        this.restoreConfiguredTvProvider();
      },
    });
  }

  // -- Library selection / browse --

  /** Load the browse list for the selected libraries, merged and de-duplicated. */
  loadItems(): void {
    this.itemsChanged$.next();
    this.items = [];
    this.itemFilter = '';
    this.errorMessage = '';
    this.currentPage = 1;

    if (!this.selectedLibraries.length) {
      this.loadingItems = false;
      return;
    }

    this.loadingItems = true;
    const loads = this.selectedLibraries.map(lib => this.mediaType === 'tv'
      ? this.libraryService.getShows(lib, this.activeSource)
      : this.libraryService.getMovies(lib, this.activeSource));
    forkJoin(loads).pipe(takeUntil(this.itemsChanged$), takeUntil(this.destroy$)).subscribe({
      next: (results: any[]) => {
        const merged: BrowseItem[] = [];
        for (const res of results) {
          if (res?.error) continue;
          const arr = Array.isArray(res) ? res : (res.movies || res.shows || []);
          merged.push(...arr);
        }
        this.items = this.dedupeItems(merged);
        this.loadingItems = false;
        this.prefetchNextPage();
      },
      error: (err) => {
        this.errorMessage = this.friendlyError(err.error?.error || this.i18n.translate('recommended.libraryError'));
        this.loadingItems = false;
      }
    });
  }

  /** De-duplicate browse items that appear in more than one selected library. */
  private dedupeItems(items: BrowseItem[]): BrowseItem[] {
    const seen = new Set<string>();
    const out: BrowseItem[] = [];
    for (const it of items) {
      const key = it.tmdbId ? `t:${it.tmdbId}`
        : it.tvdbId ? `v:${it.tvdbId}`
        : `n:${(it.name || '').toLowerCase()}|${it.year}`;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(it);
    }
    return out;
  }

  private restoreCompletedScan(): void {
    const cached = this.completedScan;
    if (!cached) return;
    this.useMovie(cached.movie);
    this.allGaps = cached.gaps;
    this.savedScanInfo = null;
    this.ratingFilterComplete = cached.ratingFilterComplete;
    this.downloaderLibraries = [...cached.routingLibraries];
    this.totalOwned = cached.totalOwned;
    this.scanMode = true;
    this.applyFilter();
  }

  private cacheCompletedScan(
    libraries: string[], gaps: Gap[], totalOwned: number, completedAt: string | null = null,
    ratingFilterComplete = true, warning = '', movie?: MovieSnapshot,
  ): void {
    this.completedScans.set(this.scanContextKey(), {
      libraries: [...libraries], gaps, totalOwned, routingLibraries: [...this.downloaderLibraries],
      completedAt, ratingFilterComplete, warning, movie,
    });
  }

  private scanContext(): string[] {
    const identity: string[] = [this.activeSource, this.activeServerName, this.mediaType];
    if (this.mediaType === 'tv') identity.push(this.tvProvider);
    return identity;
  }

  private scanContextKey(): string {
    return JSON.stringify(this.scanContext());
  }

  private scanKey(libraries: string[]): string {
    return JSON.stringify([...this.scanContext(), [...libraries].sort()]);
  }

  toggleLibrarySelection(libTitle: string): void {
    if (this.loadingGaps) return;
    const idx = this.selectedLibraries.indexOf(libTitle);
    if (idx >= 0) {
      this.selectedLibraries.splice(idx, 1);
    } else {
      this.selectedLibraries.push(libTitle);
    }
    this.scanLibraries.save(this.mediaType, this.activeSource, this.activeServerName, this.selectedLibraries);
    if (this.scanMode || this.selectedItem) {
      this.itemsChanged$.next();
      this.items = [];
      this.loadingItems = false;
      return;
    }
    this.loadItems();
  }

  isLibrarySelected(libTitle: string): boolean {
    return this.selectedLibraries.includes(libTitle);
  }

  // -- Scan --

  scanLibrary(freshScan = false): void {
    if (freshScan) {
      this.showFreshScanConfirm = true;
      return;
    }
    this.startScan(false);
  }

  /** Merge additions when possible. Rebuild from cached TMDB data after removals. */
  updateScan(): void {
    this.startScan(false, true);
  }

  onFreshScanConfirm(): void {
    this.showFreshScanConfirm = false;
    this.startScan(true);
  }

  onFreshScanCancel(): void {
    this.showFreshScanConfirm = false;
  }

  private startScan(freshScan: boolean, incremental = false): void {
    this.restoreConfiguredTvProvider();
    this.showAdvanced = false;
    this.cancelResultRequests();
    this.freshScanActive = freshScan;
    this.incrementalActive = incremental;
    this.scanMode = true;
    this.savedScanInfo = null;
    this.selectedItem = null;
    this.loadingGaps = true;
    this.scanProgress = null;
    this.errorMessage = '';

    const scanLibraries = [...this.selectedLibraries];
    this.downloaderLibraries = [...scanLibraries];

    if (this.mediaType === 'tv') {
      this.tvdb.startScan({
        provider: this.tvProvider,
        source: this.activeSource,
        libraryNames: scanLibraries,
        showExisting: true,
        freshScan,
      }).pipe(takeUntil(this.resultsChanged$), takeUntil(this.destroy$)).subscribe({
        next: () => this.startPolling(scanLibraries),
        error: (err) => {
          this.finishUnsuccessfulScan(err.error?.error || this.i18n.translate('recommended.startScanError'));
        }
      });
      return;
    }

    // The backend loads and validates every library before starting the scan.
    this.recommendationService.startScan(scanLibraries, true, freshScan, this.activeSource, incremental).pipe(
      takeUntil(this.resultsChanged$), takeUntil(this.destroy$),
    ).subscribe({
      next: res => {
        this.incrementalActive = res.mode === 'incremental';
        this.startPolling(scanLibraries);
      },
      error: err => {
        this.finishUnsuccessfulScan(err.error?.error || this.i18n.translate('recommended.startScanError'));
      },
    });
  }

  private startPolling(scanLibraries: string[]): void {
    this.stopPolling();
    this.pollSub = timer(0, this.mediaType === 'tv' ? 1500 : 1000).pipe(
      takeUntil(this.destroy$),
      exhaustMap(() => this.mediaType === 'tv'
        ? this.tvdb.getScanProgress(this.tvProvider)
        : this.recommendationService.getScanProgress()),
    ).subscribe({
        next: (progress: any) => {
          this.scanProgress = this.normalizeProgress(progress);

          if (progress.status === 'done') {
            this.stopPolling();
            this.errorMessage = '';
            this.loadingGaps = false;
            this.scanProgress = null;
            const scanLibs = progress.libraries?.length ? progress.libraries : [...scanLibraries];
            this.rememberScanProgress(progress, scanLibs);
            this.restoreCompletedScan();
          } else if (progress.status === 'error') {
            this.finishUnsuccessfulScan(progress.error || this.i18n.translate('recommended.scanFailed'));
          } else if (progress.status === 'cancelled' || progress.status === 'idle') {
            this.stopped = progress.status === 'cancelled';
            this.finishUnsuccessfulScan('');
          }
        },
        error: () => {
          this.finishUnsuccessfulScan(this.i18n.translate('recommended.scanConnectionLost'));
        }
      });
  }

  stopScan(): void {
    if (!this.scanningLibrary || this.stopping || !this.scanProgress) return;
    this.stopping = true;
    this.errorMessage = '';
    const cancel$ = this.mediaType === 'tv'
      ? this.tvdb.cancelScan(this.tvProvider)
      : this.recommendationService.cancelScan();
    // Acknowledgement does not guarantee that the worker has released its resources.
    const poll = this.pollSub;
    cancel$.pipe(timeout(15000), takeUntil(this.resultsChanged$), takeUntil(this.destroy$)).subscribe({
      error: () => {
        if (!this.stopping || this.pollSub !== poll) return;
        this.stopping = false;
        this.errorMessage = this.i18n.translate('scanControls.cancelFailed');
      },
    });
  }

  private finishUnsuccessfulScan(message: string): void {
    this.stopPolling();
    this.loadingGaps = false;
    this.scanProgress = null;
    this.scanMode = false;
    this.restoreCompletedScan();
    this.errorMessage = message;
  }

  private stopPolling(): void {
    this.stopping = false;
    this.pollSub?.unsubscribe();
    this.pollSub = null;
  }

  private normalizeProgress(p: any): UnifiedProgress {
    const processed = p.processed || 0;
    const total = p.total || 0;

    if (this.mediaType === 'tv') {
      const phase = p.phase || 'shows';
      const phaseLabel = phase === 'franchises'
        ? this.i18n.translate('scanControls.loadingFranchises')
        : phase === 'titles'
          ? this.i18n.translate('recommended.fetchingMissing')
          : this.i18n.translate('recommended.checkingShows');
      return {
        label: phaseLabel,
        unit: phase === 'shows' ? 'scan.shows' : phase === 'franchises' ? 'scan.franchises' : 'scan.titles',
        processed, total,
        currentLabel: phase === 'shows' ? (p.current_show || '') : '',
        groupsFound: p.franchises_found || 0,
        groupsLabel: this.i18n.translate(this.tvProvider === 'tmdb'
          ? 'recommended.recommendationGroupsChecked'
          : 'recommended.franchisesFound'),
      };
    }

    return {
      label: this.i18n.translate('recommended.scanningMovies'),
      unit: 'scan.movies',
      processed, total,
      currentLabel: p.current_movie || '',
      groupsFound: p.collections_found || 0,
      groupsLabel: this.i18n.translate('recommended.collectionsFound'),
    };
  }

  // -- Single-item lookup --

  selectItem(item: BrowseItem): void {
    this.ratingFilterComplete = true;
    this.cancelResultRequests();
    this.selectedItem = item;
    this.savedScanInfo = null;
    this.scanMode = false;
    this.loadingGaps = true;
    this.allGaps = [];
    this.collectionGroups = [];
    this.crossCheckLibraries = [];
    this.errorMessage = '';
    this.fetchGapsForSelectedItem();
  }

  toggleCrossCheckLibrary(libTitle: string): void {
    const idx = this.crossCheckLibraries.indexOf(libTitle);
    if (idx >= 0) {
      this.crossCheckLibraries.splice(idx, 1);
    } else {
      this.crossCheckLibraries.push(libTitle);
    }
  }

  recheckWithLibraries(): void {
    this.cancelResultRequests(false);
    this.loadingGaps = true;
    this.errorMessage = '';
    this.fetchGapsForSelectedItem();
  }

  selectCustomTvList(listId: number | null): void {
    this.cancelResultRequests(false);
    this.selectedTvListId = listId;
    this.allGaps = [];
    this.applyFilter();
    this.errorMessage = '';
    if (listId === null) return;
    this.loadingGaps = true;
    this.fetchGapsForSelectedItem();
  }

  private fetchGapsForSelectedItem(): void {
    if (!this.selectedItem) return;
    this.downloaderLibraries = [...this.selectedLibraries];

    if (this.mediaType === 'tv') {
      const providerId = this.tvProvider === 'tmdb' ? this.selectedItem.tmdbId : this.selectedItem.tvdbId;
      if (typeof providerId !== 'number') {
        const providerName = this.tvProvider === 'tmdb' ? 'TMDB' : 'TheTVDB';
        this.errorMessage = this.i18n.translate('recommended.missingProviderId', {
          title: this.selectedItem.name,
          provider: providerName,
        });
        this.loadingGaps = false;
        return;
      }
      const libs = [...this.selectedLibraries];
      const request = this.tvProvider === 'tmdb'
        ? this.tvdb.getShowGaps(providerId, libs, true, this.activeSource, null, 'tmdb')
        : this.tvdb.getShowGaps(providerId, libs, true, this.activeSource, this.selectedTvListId);
      request
        .pipe(takeUntil(this.resultsChanged$), takeUntil(this.destroy$)).subscribe({
        next: (result) => {
          this.useMovie(result);
          this.customTvLists = result.customLists;
          this.hasOfficialTvList = result.hasOfficialList;
          this.allGaps = this.normalizeGaps(result.gaps);
          if (result.allOwned || (this.allGaps.length > 0 && this.allGaps.every(g => g.owned))) this.view = 'all';
          this.applyFilter();
          this.loadingGaps = false;
        },
        error: (err) => {
          this.errorMessage = err.error?.error || this.i18n.translate('recommended.tvError');
          this.loadingGaps = false;
        }
      });
      return;
    }

    // Owned set = the libraries selected in the toolbar plus any extra the user
    // ticked in this single-movie view.
    const owned = [...new Set([...this.selectedLibraries, ...this.crossCheckLibraries])];
    this.recommendationService.getGapsForMovie(
      this.selectedItem as any,
      owned[0] || '',
      true,
      this.activeSource,
      owned.slice(1)
    ).pipe(takeUntil(this.resultsChanged$), takeUntil(this.destroy$)).subscribe({
      next: result => {
        this.useMovie(result);
        this.allGaps = this.normalizeGaps(result.gaps);
        if (result.allOwned || (this.allGaps.length > 0 && this.allGaps.every(g => g.owned))) this.view = 'all';
        this.applyFilter();
        this.loadingGaps = false;
      },
      error: () => {
        this.errorMessage = this.i18n.translate('recommended.collectionError');
        this.loadingGaps = false;
      }
    });
  }

  // -- Gap normalization --

  private normalizeGaps(raw: any[]): Gap[] {
    if (!Array.isArray(raw)) return [];
    if (this.mediaType === 'tv') {
      return raw.map(g => ({
        id: this.tvProvider === 'tmdb' ? g.tmdbId : g.tvdbId,
        name: g.name,
        year: g.year,
        releaseDate: g.releaseDate,
        posterUrl: g.posterUrl ?? null,
        overview: g.overview || '',
        groupName: this.tvProvider === 'tmdb'
          ? this.tmdbRecommendationGroup(g)
          : (g.franchiseName || this.i18n.translate('recommended.unknownFranchise')),
        owned: !!g.owned,
        externalUrl: this.tvProvider === 'tmdb'
          ? `https://www.themoviedb.org/tv/${g.tmdbId}`
          : g.slug ? `https://thetvdb.com/series/${g.slug}` : `https://thetvdb.com/dereferrer/series/${g.tvdbId}`,
        radarrEligible: false,
        sonarrEligible: !g.orphan && (!!g.tvdbId || (this.tvProvider === 'tmdb' && !!g.tmdbId)),
        tmdbId: g.tmdbId,
        tvdbId: g.tvdbId,
        imdbId: g.imdbId,
        libraries: Array.isArray(g.libraries) ? g.libraries : [],
      }));
    }
    return raw.map(g => ({
      id: g.tmdbId,
      name: g.name,
      year: g.year,
      releaseDate: g.releaseDate,
      posterUrl: g.posterUrl ?? null,
      overview: g.overview || '',
      groupName: g.collectionName || this.i18n.translate('recommended.unknownCollection'),
      owned: !!g.owned,
      externalUrl: this.movieExternalUrl(g.tmdbId),
      radarrEligible: !g.orphan && !!g.tmdbId,
      imdbId: g.imdbId, imdbRating: g.imdbRating, imdbVotes: g.imdbVotes,
      sonarrEligible: false,
      tmdbRating: g.voteAverage ?? undefined,
      tmdbVotes: g.voteCount ?? undefined,
      genreIds: g.genreIds || [],
      popularity: g.popularity || 0,
      libraries: Array.isArray(g.libraries) ? g.libraries : [],
    }));
  }

  private tmdbRecommendationGroup(gap: any): string {
    let source = gap.recommendationSource;
    // Preserve grouping for scans saved before recommendationSource was added.
    if (!source && typeof gap.franchiseName === 'string'
        && gap.franchiseName.startsWith('Recommended from ')) {
      source = gap.franchiseName.slice('Recommended from '.length);
    }
    return source
      ? this.i18n.translate('recommended.recommendedFrom', { title: source })
      : this.i18n.translate('recommended.tmdbRecommendations');
  }

  /** Build the poster/title link for a movie, honoring the IMDb preference. */
  private movieExternalUrl(tmdbId: number | null | undefined): string {
    if (!tmdbId) return '';
    return this.externalLinkProvider === 'imdb'
      ? `${environment.apiUrl}/tmdb/movie/${tmdbId}/imdb`
      : `https://www.themoviedb.org/movie/${tmdbId}`;
  }

  /**
   * Live results-page switch between TMDB/IMDb links. Recomputes movie links in
   * place and persists the choice as the new default (mirrors the gap filters).
   */
  onLinkProviderChange(): void {
    if (this.mediaType === 'movie') {
      const gaps = this.movie ? this.filteredGroups.flatMap(group => group.gaps) : this.allGaps;
      for (const gap of gaps) gap.externalUrl = this.movieExternalUrl(gap.id);
    }
    this.preferencesService.save({ externalLinkProvider: this.externalLinkProvider })
      .subscribe({ next: () => {}, error: () => {} });
  }

  /** Load the chosen sorting/filter source even when its card badges are hidden. */
  loadImdbRatings(retry = false): void {
    if (this.mediaType !== 'movie' || (!this.showImdbRatings && this.ratingSource !== 'imdb')) return;
    if (this.movie) {
      if (!this.imdbRatings.loading && (!this.imdbRatings.loaded || retry)) this.readMovies(false, true);
      return;
    }
    this.syncImdbResults();
    this.imdbRatings.load(this.allGaps, () => this.applyFilter(false), retry);
  }

  private syncImdbResults(): void {
    if (this.imdbGaps !== this.allGaps) {
      this.imdbRatings.reset();
      this.imdbGaps = this.allGaps;
    }
  }

  onRatingSourceChange(): void {
    this.preferencesService.save({ ratingSource: this.ratingSource }).subscribe({ error: () => {} });
    this.applyFilter();
  }

  // -- Filters --

  /** Sort/genre dropdown change: re-filter and remember the choice. */
  setResultSort(sort: MissingSortKey): void {
    if (this.sortBy !== sort && (sort === 'missingCount' || sort === 'default')) {
      this.sortDirection = undefined;
    }
    this.sortBy = sort;
    this.onResultFilterChange();
  }

  setResultSortDirection(direction: SortDirection): void {
    this.sortDirection = direction;
    this.onResultFilterChange();
  }

  groupDisplayName(name: string, heading = false): string {
    if (this.mediaType === 'tv' && this.tvProvider === 'tmdb') return name;
    if (name === this.i18n.translate('discovery.exclusionsOutsideResults')) return name;
    const title = collectionName(name);
    return heading ? this.i18n.translate(this.groupSortLabel) + ' · ' + title : title;
  }

  get groupSortLabel(): string {
    if (this.mediaType === 'movie') return 'discovery.sort.collection';
    return this.tvProvider === 'tmdb' ? 'discovery.sort.sourceShow' : 'discovery.sort.franchise';
  }

  get groupActionLabel(): string {
    if (this.mediaType === 'movie') return this.showExclusions ? 'recommended.restoreCollection' : 'recommended.excludeCollection';
    if (this.tvProvider === 'tmdb') return this.showExclusions ? 'recommended.restoreRecommendations' : 'recommended.excludeRecommendations';
    return this.showExclusions ? 'recommended.restoreFranchise' : 'recommended.excludeFranchise';
  }

  tableSortOrder(sort: TableSort): 'ascending' | 'descending' | 'none' {
    if (this.sortBy !== sort) return 'none';
    const direction = this.sortDirection ?? (sort === 'name' ? 'asc' : 'desc');
    return direction === 'asc' ? 'ascending' : 'descending';
  }

  tableSortHint(sort: TableSort): string {
    const hints = this.mediaType === 'movie' ? MOVIE_SORT_HINTS : TV_SORT_HINTS;
    return hints[sort][this.nextTableSortDirection(sort)];
  }

  toggleTableSort(sort: TableSort): void {
    this.sortDirection = this.nextTableSortDirection(sort);
    this.setResultSort(sort);
  }

  private nextTableSortDirection(sort: TableSort): SortDirection {
    return this.tableSortOrder(sort) === 'ascending' ? 'desc' : 'asc';
  }

  get movieFilterCount(): number {
    return [this.minRating > 0, this.minVoteCount > 0, this.genreFilter != null, !!this.resultLibrary]
      .filter(Boolean).length;
  }

  get seriesFilterCount(): number {
    return [this.seriesYear, this.seriesGroup, this.resultLibrary].filter(Boolean).length;
  }

  resetSeriesFilters(): void {
    this.searchFilter = '';
    this.seriesYear = '';
    this.seriesGroup = '';
    this.resultLibrary = '';
    this.applyFilter();
  }

  resetMovieFilters(): void {
    this.searchFilter = '';
    this.resultLibrary = '';
    this.seriesYear = '';
    this.seriesGroup = '';
    this.genreFilter = null;
    this.minRating = 0;
    this.minVoteCount = 0;
    this.onResultFilterChange();
  }

  onResultFilterChange(): void {
    this.applyFilter();
    this.saveMissingFilters();
  }

  /** Persist the Missing-view display filters so they survive a refresh. Stored
   * separately from the hideOwned/hideFuture scan defaults (see MissingFilters).
   * Fire-and-forget; no-op until preferences have finished loading. */
  private saveMissingFilters(): void {
    if (!this.filtersLoaded) return;
    const missingFilters: MissingFilters = {
      view: this.view,
      sortBy: this.sortBy,
      sortDirection: this.sortDirection,
      genreFilter: this.genreFilter,
      showFuture: this.showFuture,
      minRating: this.minRating,
      minVoteCount: this.minVoteCount,
    };
    this.preferencesService.save({ missingFilters }).subscribe({ next: () => {}, error: () => {} });
  }

  /** Persist the per-provider rating toggles so they stick as the new default. */
  onRatingPrefsChange(): void {
    this.preferencesService.save({
      showImdbRatings: this.showImdbRatings,
      showTmdbRatings: this.showTmdbRatings,
    }).subscribe({ next: () => {}, error: () => {} });
    this.applyFilter();
  }

  setView(view: 'all' | 'owned' | 'missing'): void {
    const returningToPreviousView = this.showExclusions && this.view === view;
    this.showExclusions = false;
    this.view = view;
    this.applyFilter(!returningToPreviousView);
    this.saveMissingFilters();
  }

  displayExclusions(): void {
    this.showExclusions = true;
    this.applyFilter(false);
  }

  /** Display name of the active genre filter, or null when none is set. */
  get activeGenreName(): string | null {
    if (this.genreFilter == null) return null;
    return this.genres.find(g => g.id === this.genreFilter)?.name ?? null;
  }

  /** Clear the genre filter (from the results-page badge) and persist it. */
  clearGenreFilter(): void {
    this.genreFilter = null;
    this.applyFilter();
    this.saveMissingFilters();
  }

  onRatingFilterChange(): void {
    this.minRating = Math.min(10, Math.max(0, Number(this.minRating) || 0));
    this.minVoteCount = Math.max(0, Math.floor(Number(this.minVoteCount) || 0));
    this.applyFilter();
    this.saveMissingFilters();
  }

  clearRatingFilter(): void {
    this.minRating = 0;
    this.minVoteCount = 0;
    this.onRatingFilterChange();
  }

  private passesRatingFilter(gap: Gap): boolean {
    if (!this.ratingFilterActive || gap.owned || this.isFutureRelease(gap)) return true;
    // Unknown ratings in older saved scans stay visible instead of being
    // mistaken for zero. Actual zeroes still obey the thresholds.
    const rating = this.ratingSource === 'imdb' ? gap.imdbRating : gap.tmdbRating;
    const votes = this.ratingSource === 'imdb' ? gap.imdbVotes : gap.tmdbVotes;
    return (rating == null || rating >= this.minRating)
      && (votes == null || votes >= this.minVoteCount);
  }

  // NOTE: mirrored on the backend by `_is_future_release` in
  // backend/app/services/scan_history.py (used so scheduled scans count gaps
  // the same way). Keep the two in sync if this logic changes.
  isFutureRelease(gap: Gap): boolean {
    const today = new Date().toISOString().slice(0, 10);
    // Prefer an exact date (movie release date or TV first-aired date).
    if (gap.releaseDate) return gap.releaseDate > today;
    // No exact date (e.g. a reopened saved scan whose gaps were stripped of the
    // release date): fall back to the year, the same for movies and TV. Without
    // a usable year, treat the title as unreleased until a release is known.
    const year = parseInt(String(gap.year), 10);
    return year > 0 ? year > new Date().getFullYear() : true;
  }

  isIgnored(gap: Gap): boolean {
    return this.movie ? this.showExclusions : this.ignoredIds.has(gap.id);
  }

  get ignoreConfirmationMessage(): string {
    return this.pendingIgnoreGap
      ? this.i18n.translate('recommended.confirmExclusion', { name: this.pendingIgnoreGap.name })
      : '';
  }

  private get confirmationMode() {
    return confirmationMode(this.mediaType === 'movie' ? 'movies' : this.tvProvider);
  }

  toggleIgnore(gap: Gap, event: Event): void {
    event.stopPropagation();
    if (this.groupExclusionSaving || this.pendingGroupExclusion) return;
    if (this.movie) return this.previewMovie(gap);
    if (this.ignoredIds.has(gap.id)) {
      const sharedLibraries = this.sharedRestoreLibraries([gap.id]);
      if (sharedLibraries.length || this.confirmationMode === 'always') {
        this.pendingGroupExclusion = {
          name: gap.name, ids: [gap.id], excluded: false, context: this.scanContextKey(),
          library: this.resultLibrary, individualRestore: true, sharedLibraries,
        };
        return;
      }
      this.ignoredIds.delete(gap.id);
      this.ignoreRemove(gap.id).pipe(takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe({
        error: () => {
          this.ignoredIds.add(gap.id);
          this.errorMessage = this.i18n.translate('recommended.exclusionError');
          this.applyFilter(false);
        },
      });
      this.applyFilter(false);
      return;
    }

    this.pendingIgnoreGap = gap;
    if (this.confirmationMode === 'off' && !this.sharedRestoreLibraries([gap.id]).length) this.onIgnoreConfirm();
  }

  onIgnoreConfirm(): void {
    const gap = this.pendingIgnoreGap;
    this.pendingIgnoreGap = null;
    if (gap && this.movie && this.pendingMovie) {
      const request = this.pendingMovie;
      this.pendingMovie = undefined;
      return this.applyMovie(request);
    }
    if (!gap || this.ignoredIds.has(gap.id)) return;

    this.ignoredIds.add(gap.id);
    this.ignoreAdd(gap.id).pipe(takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe({
      error: () => {
        this.ignoredIds.delete(gap.id);
        this.errorMessage = this.i18n.translate('recommended.exclusionError');
        this.applyFilter(false);
      },
    });
    this.applyFilter(false);
  }

  onIgnoreCancel(): void {
    this.pendingIgnoreGap = null;
  }

  // A rendered group can contain just one page or a run of sorted rows.
  // Resolve by name so bulk actions use the full group in the active view.
  private groupByName = new Map<string, GapGroup>();
  fullGroupOf(group: GapGroup): GapGroup {
    return this.groupByName.get(group.name) ?? group;
  }

  missingTitlesInGroup(group: GapGroup): number {
    return this.missingCountsByGroup.get(group.name) ?? 0;
  }

  isGroupOpen(group: GapGroup): boolean {
    const toggled = this.toggledGroups[this.resultView][this.mediaType].has(group.name);
    // Tables expand by default, card stacks start collapsed.
    return this.resultView === 'table' ? !toggled : toggled;
  }

  get anyGroupOpen(): boolean {
    return this.visibleGroups.some(group => this.isGroupOpen(group));
  }

  togglePageGroups(): void {
    const collapse = this.anyGroupOpen;
    for (const group of this.visibleGroups) {
      if (this.isGroupOpen(group) === collapse) this.toggleGroup(group);
    }
  }

  toggleGroup(group: GapGroup): void {
    const toggled = this.toggledGroups[this.resultView][this.mediaType];
    if (!toggled.delete(group.name)) toggled.add(group.name);
  }

  ignoreCollection(group: GapGroup, event: Event): void {
    this.requestGroupExclusion(group, event, true);
  }

  unignoreCollection(group: GapGroup, event: Event): void {
    this.requestGroupExclusion(group, event, false);
  }

  private requestGroupExclusion(group: GapGroup, event: Event, excluded: boolean): void {
    event.stopPropagation();
    if (this.groupExclusionSaving || this.pendingGroupExclusion || this.pendingIgnoreGap) return;
    if (this.movie) return this.previewMovie(group);
    const candidates = this.fullGroupOf(group).gaps.filter(gap => excluded
      ? !gap.owned && !this.ignoredIds.has(gap.id)
      : this.ignoredIds.has(gap.id));
    const ids = [...new Set(candidates.map(gap => gap.id))];
    if (ids.length) {
      this.pendingGroupExclusion = {
        name: this.groupDisplayName(group.name), ids, excluded, context: this.scanContextKey(), library: this.resultLibrary,
        sharedLibraries: excluded ? [] : this.sharedRestoreLibraries(ids),
      };
      if (this.confirmationMode === 'off' && !this.sharedRestoreLibraries(ids).length) this.onGroupExclusionConfirm();
    }
  }

  private sharedRestoreLibraries(ids: number[]): string[] {
    const requested = new Set(ids);
    const byTitle = new Map<number, Set<string>>();
    for (const gap of this.allGaps) {
      if (!requested.has(gap.id) || !gap.libraries?.length) continue;
      const libraries = byTitle.get(gap.id) ?? new Set<string>();
      for (const library of gap.libraries) libraries.add(library);
      byTitle.set(gap.id, libraries);
    }
    const shared = new Set<string>();
    for (const libraries of byTitle.values()) {
      if (libraries.size > 1) for (const library of libraries) shared.add(library);
    }
    return [...shared].sort();
  }

  get groupExclusionMessage(): string {
    const action = this.pendingGroupExclusion;
    if (!action) return '';
    const count = action.count ?? action.ids.length;
    let key = action.excluded
      ? (count === 1 ? 'recommended.confirmExcludeOneInGroup' : 'recommended.confirmExcludeInGroup')
      : (count === 1 ? 'recommended.confirmRestoreOneInGroup' : 'recommended.confirmRestoreInGroup');
    if (action.individualRestore) key = 'recommended.confirmRestoreTitle';
    const message = this.i18n.translate(key, { name: action.name, count });
    return action.sharedLibraries?.length
      ? message + ' ' + this.i18n.translate('recommended.restoreSharedScope', { libraries: action.sharedLibraries.join(', ') })
      : message;
  }

  onGroupExclusionConfirm(): void {
    const action = this.pendingGroupExclusion;
    this.pendingGroupExclusion = null;
    if (!action || this.groupExclusionSaving || action.context !== this.scanContextKey()
        || action.library !== this.resultLibrary) return;

    if (action.request) return this.applyMovie(action.request);
    const ids = action.ids.filter(id => this.ignoredIds.has(id) !== action.excluded);
    if (!ids.length) return;
    if (ids.length !== action.ids.length) {
      this.pendingGroupExclusion = {
        ...action, ids, sharedLibraries: action.excluded ? [] : this.sharedRestoreLibraries(ids),
      };
      return;
    }

    this.errorMessage = '';
    this.groupExclusionSaving = true;
    const request = action.individualRestore ? this.ignoreRemove(ids[0])
      : action.excluded ? this.ignoreAddBulk(ids) : this.ignoreRemoveBulk(ids);
    request.pipe(
      takeUntil(this.mediaChanged$), takeUntil(this.destroy$),
      finalize(() => { this.groupExclusionSaving = false; }),
    ).subscribe({
      next: () => {
        if (action.context !== this.scanContextKey()) return;
        for (const id of ids) {
          if (action.excluded) this.ignoredIds.add(id);
          else this.ignoredIds.delete(id);
        }
        this.applyFilter(false);
      },
      error: () => {
        if (action.context === this.scanContextKey()) {
          this.errorMessage = this.i18n.translate('recommended.groupExclusionFailed');
        }
      },
    });
  }

  collectionHasUnignoredGaps(group: GapGroup): boolean {
    if (this.movie) return !!group.eligible;
    return this.fullGroupOf(group).gaps.some(g => !g.owned && !this.ignoredIds.has(g.id));
  }

  private ignoreAdd(id: number) {
    return this.mediaType === 'tv' ? this.tvdb.addIgnored(id, this.tvProvider) : this.recommendationService.addIgnored(id);
  }
  private ignoreAddBulk(ids: number[]) {
    return this.mediaType === 'tv' ? this.tvdb.addIgnoredBulk(ids, this.tvProvider) : this.recommendationService.addIgnoredBulk(ids);
  }
  private ignoreRemove(id: number) {
    return this.mediaType === 'tv' ? this.tvdb.removeIgnored(id, this.tvProvider) : this.recommendationService.removeIgnored(id);
  }
  private ignoreRemoveBulk(ids: number[]) {
    return this.mediaType === 'tv' ? this.tvdb.removeIgnoredBulk(ids, this.tvProvider) : this.recommendationService.removeIgnoredBulk(ids);
  }

  clearResults(): void {
    this.cancelResultRequests();
    this.selectedItem = null;
    this.scanMode = false;
    this.savedScanInfo = null;
    this.allGaps = [];
    this.collectionGroups = [];
    this.filteredGroups = [];
    this.searchFilter = '';
    this.errorMessage = '';
  }

  exportResults(format: ExportFormat): void {
    if (this.movie) {
      this.recommendationService.exportMovies({ ...this.movieQuery(), format }).pipe(
        takeUntil(this.resultsChanged$), takeUntil(this.destroy$),
      ).subscribe({
        next: blob => {
          const link = document.createElement('a');
          link.href = URL.createObjectURL(blob);
          link.download = `gaps-export-${new Date().toISOString().slice(0, 10)}.${format}`;
          link.click();
          setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        },
        error: () => { this.errorMessage = this.i18n.translate('recommended.collectionError'); },
      });
      return;
    }
    const gaps = this.orderedGroups.flatMap(g => g.gaps);
    this.exportService.exportGaps(gaps, format).catch(() => {});
  }

  get showSettingsLink(): boolean {
    return !!this.errorMessage && (this.errorMessage.includes('Settings') ||
      ['recommended.serverSession', 'recommended.serverDisconnected', 'recommended.tokenExpired']
        .some(key => this.errorMessage.endsWith(this.i18n.translate(key))));
  }

  private friendlyError(msg: string): string {
    const lower = msg.toLowerCase();
    if (lower.includes('server not found') || lower.includes('no active server')) {
      return `${msg}. ${this.i18n.translate('recommended.serverSession')}`;
    }
    if (lower.includes('not connected')) {
      return `${msg}. ${this.i18n.translate('recommended.serverDisconnected')}`;
    }
    if (lower.includes('invalid token') || lower.includes('unauthorized')) {
      return `${msg}. ${this.i18n.translate('recommended.tokenExpired')}`;
    }
    return msg;
  }

  onPageChange(delta: number): void {
    this.currentPage += delta;
    this.prefetchNextPage();
  }

  prefetchNextPage(): void {
    this.cancelPosterPrefetch();
    if (!this.posterPrefetch || this.scanMode || this.selectedItem || this.loadingItems) return;
    const nextPage = this.currentPage + 1;
    if (nextPage > this.totalPages) return;
    const start = (nextPage - 1) * this.itemsPerPage;
    const urls = [...new Set(this.filteredItems.slice(start, start + this.itemsPerPage)
      .map(item => item.posterUrl).filter((url): url is string => !!url))];
    const generation = this.posterPrefetchGeneration;
    // Give the visible grid first use of the connection. Fetch at most two
    // background posters at a time instead of queuing a whole page ahead of it.
    this.posterPrefetchTimer = setTimeout(() => {
      if (generation !== this.posterPrefetchGeneration || this.scanMode || this.selectedItem) return;
      const loadNext = () => {
        if (generation !== this.posterPrefetchGeneration) return;
        const url = urls.shift();
        if (!url) return;
        const img = new Image();
        img.fetchPriority = 'low';
        img.decoding = 'async';
        this.prefetchImages.add(img);
        img.onload = img.onerror = () => {
          this.prefetchImages.delete(img);
          img.onload = img.onerror = null;
          loadNext();
        };
        img.src = url;
      };
      loadNext();
      loadNext();
    }, 500);
  }

  private cancelPosterPrefetch(): void {
    this.posterPrefetchGeneration++;
    clearTimeout(this.posterPrefetchTimer);
    for (const img of this.prefetchImages) {
      img.onload = img.onerror = null;
      img.removeAttribute('src');
    }
    this.prefetchImages.clear();
  }

  private movie?: MovieSnapshot;
  private savedMovieId = '';
  private movieLibraries: string[] = [];
  private movieGenres: number[] = [];
  private movieRequest?: Subscription;
  protected moviePage = 0;
  protected fetchingMovies = false;
  protected moviePageFailure = '';
  protected readonly nextPage = new PageRead();
  protected readonly resultSearch = new ResultSearch();
  private refreshingMovie = false;
  private pendingMovie?: object;

  get resultSize(): number {
    return this.movie?.resultSize ?? this.allGaps.length;
  }

  private seriesOptionsLoaded = false;

  private useMovie(snapshot?: MovieSnapshot, savedId = ''): void {
    this.movieRequest?.unsubscribe();
    this.moviePageFailure = '';
    this.nextPage.state = 'idle';
    this.seriesOptionsLoaded = false;
    this.movie = snapshot?.snapshotId ? snapshot : undefined;
    this.savedMovieId = savedId;
    this.movieLibraries = [];
    this.movieGenres = [];
    this.pendingMovie = undefined;
    this.moviePage = 0;
    this.filteredGroups = [];
    this.groupByName.clear();
    this.resultEntryCount = 0;
    this.imdbRatings.reset();
  }

  private movieQuery() {
    const now = new Date();
    return {
      snapshotId: this.movie?.snapshotId, page: this.resultView === 'table' ? this.tablePage : 1,
      display: this.resultView, view: this.view, excluded: this.showExclusions,
      search: this.searchFilter, library: this.resultLibrary, future: this.showFuture,
      today: now.toISOString().slice(0, 10), year: now.getFullYear(),
      unknown: this.i18n.translate('recommended.unknownCollection'),
      ...(this.mediaType === 'tv' ? {
        seriesProvider: this.tvProvider, seriesYear: this.seriesYear, seriesGroup: this.seriesGroup,
        options: !this.seriesOptionsLoaded,
        seriesPrefix: this.tvProvider === 'tmdb'
          ? this.i18n.translate('recommended.recommendedFrom', { title: '' }) : '',
        unknown: this.i18n.translate(this.tvProvider === 'tmdb'
          ? 'recommended.tmdbRecommendations' : 'recommended.unknownFranchise'),
      } : {}),
      outside: this.i18n.translate('discovery.exclusionsOutsideResults'),
      ratingSource: this.ratingSource, genre: this.genreFilter, minRating: this.minRating,
      minVotes: this.minVoteCount, sort: this.sortBy, direction: this.sortDirection,
      imdb: this.imdbRatings.loaded,
    };
  }

  private readMovies(append = false, ratings = false, typing = false): void {
    this.movieRequest?.unsubscribe();
    this.fetchingMovies = true;
    const query = this.movieQuery();
    if (append) query.page = this.moviePage + 1;
    if (ratings) {
      query.imdb = true;
      this.imdbRatings.loading = true;
      this.imdbRatings.error = '';
    }
    this.movieRequest = this.recommendationService.moviePage(query).pipe(
      this.resultSearch.wait(typing),
      this.nextPage.track(append),
      takeUntil(this.resultsChanged$), takeUntil(this.destroy$),
      finalize(() => {
        this.fetchingMovies = false;
        this.imdbRatings.loading = false;
      }),
    ).subscribe({
      next: result => {
        this.refreshingMovie = false;
        if (this.moviePageFailure === this.errorMessage) this.errorMessage = '';
        this.moviePageFailure = '';
        this.movieLibraries = result.libraries;
        this.movieGenres = result.genres;
        if (result.seriesGroups && result.seriesYears) {
          this.seriesOptionsLoaded = true;
          this.seriesGroups = result.seriesGroups.sort((a, b) => a.localeCompare(b));
          this.seriesYears = result.seriesYears;
          if (!this.seriesYears.includes(this.seriesYear)) this.seriesYear = '';
          if (!this.seriesGroups.includes(this.seriesGroup)) this.seriesGroup = '';
          if (query.seriesYear !== this.seriesYear || query.seriesGroup !== this.seriesGroup) {
            this.readMovies();
            return;
          }
        }
        if (this.resultLibrary && !result.libraries.includes(this.resultLibrary)) {
          this.resultLibrary = '';
          this.readMovies();
          return;
        }
        if (ratings) this.imdbRatings.loaded = true;
        this.availableGenres = this.genres.filter(g => result.genres.includes(g.id))
          .sort((a, b) => a.name.localeCompare(b.name));
        this.missingCount = result.missingCount;
        this.ownedCount = result.ownedCount;
        this.tvResultCount = result.ownedCount + result.missingCount;
        this.exclusionCount = result.exclusionCount;
        this.ratingHiddenCount = result.ratingHiddenCount;
        this.resultEntryCount = result.resultEntryCount;
        this.moviePage = result.page;
        if (query.display === 'table') this.storeTablePage(result.page);
        const groups = append && result.page === query.page ? [...this.filteredGroups] : [];
        if (!groups.length) this.missingCountsByGroup.clear();
        for (const raw of result.groups) {
          this.missingCountsByGroup.set(raw.name, raw.missing);
          const gaps = this.normalizeGaps(raw.gaps);
          if (this.mediaType === 'tv') for (const gap of gaps) gap.groupName = raw.name;
          const last = groups[groups.length - 1];
          if (query.display === 'cards' && last?.name === raw.name) last.gaps.push(...gaps);
          else groups.push({ ...raw, gaps, firstPosition: groups.length });
        }
        this.filteredGroups = groups;
        this.groupByName = new Map(groups.map(g => [g.name, g]));
        this.loadDownloaderStatusForResults();
        if (!query.imdb && !this.imdbRatings.error) this.loadImdbRatings();
      },
      error: err => {
        if (err.status === 409 && !this.refreshingMovie) {
          this.refreshingMovie = true;
          const saved = this.savedMovieId;
          this.useMovie();
          if (saved) this.loadSavedScan(saved);
          else if (this.selectedItem) this.fetchGapsForSelectedItem();
          else {
            this.completedScans.delete(this.scanContextKey());
            this.loadCompletedResults();
          }
        } else if (ratings) {
          this.imdbRatings.error = 'Could not load IMDb ratings. You can still open titles on IMDb.';
        } else {
          this.moviePageFailure = this.i18n.translate('recommended.collectionError');
          this.errorMessage = this.moviePageFailure;
        }
      },
    });
  }

  private previewMovie(target: Gap | GapGroup): void {
    if (this.fetchingMovies || this.pendingIgnoreGap) return;
    const single = 'id' in target;
    const query = { ...this.movieQuery(), ...(single ? { id: target.id } : { group: target.name }) };
    this.groupExclusionSaving = true;
    this.recommendationService.movieAction({ ...query, action: 'preview' }).pipe(
      takeUntil(this.resultsChanged$), takeUntil(this.destroy$),
    ).subscribe({
      next: preview => {
        this.groupExclusionSaving = false;
        const request = { ...query, signature: preview.signature, action: 'apply' };
        const automatic = !preview.shared.length && (this.confirmationMode === 'off'
          || (single && query.excluded && this.confirmationMode !== 'always'));
        if (automatic) this.applyMovie(request);
        else if (single && !query.excluded) {
          this.pendingMovie = request;
          this.pendingIgnoreGap = target;
        } else {
          this.pendingGroupExclusion = {
            ids: [], name: single ? target.name : this.groupDisplayName(target.name),
            count: preview.count, request, context: this.scanContextKey(), library: query.library,
            excluded: !query.excluded, individualRestore: single,
            sharedLibraries: query.excluded ? preview.shared : [],
          };
        }
      },
      error: () => this.movieActionFailed(),
    });
  }

  private movieActionFailed(): void {
    this.groupExclusionSaving = false;
    this.errorMessage = this.i18n.translate('recommended.groupExclusionFailed');
    this.applyFilter(false);
  }

  private applyMovie(request: object): void {
    this.groupExclusionSaving = true;
    this.recommendationService.movieAction(request).pipe(
      takeUntil(this.resultsChanged$), takeUntil(this.destroy$),
    ).subscribe({
      next: () => {
        this.groupExclusionSaving = false;
        this.applyFilter(false);
      },
      error: () => this.movieActionFailed(),
    });
  }

  applyFilter(resetPage = true, typing = false): void {
    if (this.movie) {
      if (resetPage) this.storeTablePage(1);
      this.readMovies(false, false, typing);
      return;
    }
    this.syncImdbResults();
    if (this.resultLibrary && !this.resultLibraries.includes(this.resultLibrary)) this.resultLibrary = '';
    const isTv = this.mediaType === 'tv';
    const today = new Date().toISOString().slice(0, 10);
    const matchesLibrary = (g: Gap) => !this.resultLibrary || (g.libraries || []).includes(this.resultLibrary);
    const matchesDate = (g: Gap) => {
      if (g.owned) return true;
      if (!isTv) return this.showFuture || !this.isFutureRelease(g);
      const firstAired = g.releaseDate?.slice(0, 10) || '';
      if (/^\d{4}-\d{2}-\d{2}$/.test(firstAired)) return firstAired <= today;
      const year = String(g.year).slice(0, 4);
      return !/^\d{4}$/.test(year) || year <= today.slice(0, 4);
    };
    const query = this.searchFilter.trim().toLowerCase();
    const matchesSearch = (g: Gap) => !query || g.name.toLowerCase().includes(query)
      || g.groupName.toLowerCase().includes(query);
    const yearOf = (gap: Gap) => String(gap.year || gap.releaseDate || '').slice(0, 4);
    if (isTv) {
      this.seriesYears = [...new Set(this.allGaps.map(yearOf).filter(year => /^\d{4}$/.test(year)))].sort().reverse();
      this.seriesGroups = [...new Set(this.allGaps.map(g => g.groupName).filter(Boolean))].sort((a, b) => a.localeCompare(b));
      if (!this.seriesYears.includes(this.seriesYear)) this.seriesYear = '';
      if (!this.seriesGroups.includes(this.seriesGroup)) this.seriesGroup = '';
    }
    const matchesScope = (g: Gap) => matchesLibrary(g) && (!isTv ||
      ((!this.seriesYear || yearOf(g) === this.seriesYear) && (!this.seriesGroup || g.groupName === this.seriesGroup)));
    const scoped = this.allGaps.filter(g => matchesScope(g) && matchesDate(g));
    const exclusions = this.allGaps.filter(g => this.ignoredIds.has(g.id));
    const represented = new Set(exclusions.map(entry => entry.id));
    const useTvdb = isTv && this.tvProvider === 'tvdb';
    const provider = useTvdb ? 'TheTVDB' : 'TMDB';
    const fallbackGroup = this.i18n.translate('discovery.exclusionsOutsideResults');
    for (const id of this.ignoredIds) {
      if (represented.has(id)) continue;
      exclusions.push({
        id, name: `${provider} #${id}`, groupName: fallbackGroup, year: '', posterUrl: null, overview: '',
        owned: false, radarrEligible: false, sonarrEligible: false,
        externalUrl: useTvdb ? `https://thetvdb.com/dereferrer/series/${id}`
          : `https://www.themoviedb.org/${isTv ? 'tv' : 'movie'}/${id}`,
      });
    }
    const libraryExclusions = exclusions.filter(matchesScope);
    // Legacy exclusions may have no genre or rating metadata. Keep them restorable.
    const matchesGenre = (g: Gap) => this.genreFilter == null || !!g.genreIds?.includes(this.genreFilter);
    const matchingExclusions = isTv ? libraryExclusions : libraryExclusions.filter(g =>
      !g.genreIds?.length || matchesGenre(g));
    const visibleExclusions = matchingExclusions.filter(g => matchesSearch(g) && this.passesRatingFilter(g));
    // One rule can match several recommendation sources. Keep all occurrences in the pager.
    this.exclusionCount = new Set(visibleExclusions.map(g => g.id)).size;
    let filtered = scoped.filter(g => !this.ignoredIds.has(g.id));
    if (this.showExclusions) {
      filtered = matchingExclusions;
    } else if (this.view === 'owned') {
      filtered = filtered.filter(g => g.owned);
    } else if (this.view === 'missing') {
      filtered = filtered.filter(g => !g.owned);
    }

    // Counts respect the genre filter so the headline / view-toggle badges match
    // what's actually shown — otherwise an active genre silently hides results
    // while "Missing (N)" still reports the unfiltered total.
    this.ownedCount = scoped.filter(g => g.owned && !this.ignoredIds.has(g.id) && matchesGenre(g) && matchesSearch(g)).length;
    const missing = scoped.filter(g =>
      !g.owned
      && !this.ignoredIds.has(g.id)
      && matchesGenre(g)
      && matchesSearch(g)
      && this.passesRatingFilter(g)
    );
    this.missingCount = missing.length;
    this.tvResultCount = this.ownedCount + this.missingCount;

    if (!this.showExclusions && this.genreFilter != null) {
      filtered = filtered.filter(matchesGenre);
    }
    const titleSort = this.sortBy === 'missingCount' ? 'default' : this.sortBy;
    filtered = this.gapView.sortGaps(filtered, titleSort, this.ratingSource, this.sortDirection);

    const groups = new Map<string, Gap[]>();
    for (const gap of filtered) {
      if (!groups.has(gap.groupName)) groups.set(gap.groupName, []);
      groups.get(gap.groupName)!.push(gap);
    }
    this.collectionGroups = Array.from(groups.entries()).map(([name, gaps]) => ({ name, gaps }));
    this.availableGenres = this.gapView.availableGenres(this.allGaps, this.genres);

    if (!query) {
      this.filteredGroups = this.collectionGroups;
    } else {
      this.filteredGroups = this.collectionGroups
        .map(group => ({
          name: group.name,
          gaps: group.gaps.filter(matchesSearch)
        }))
        .filter(group => group.gaps.length > 0);
    }
    this.ratingHiddenCount = 0;
    if (this.ratingFilterActive) {
      this.ratingHiddenCount = this.filteredGroups.reduce((count, group) =>
        count + group.gaps.filter(g => !this.passesRatingFilter(g)).length, 0);
      this.filteredGroups = this.filteredGroups
        .map(group => ({ ...group, gaps: group.gaps.filter(g => this.passesRatingFilter(g)) }))
        .filter(group => group.gaps.length > 0);
    }
    // Index full groups by name for per-group actions (windowed rendering may
    // hand a partial group to the template), and reset the render window.
    this.groupByName = new Map(this.filteredGroups.map(g => [g.name, g]));
    if (this.sortBy === 'missingCount') {
      this.missingCountsByGroup.clear();
      for (const gap of missing) {
        const count = this.missingCountsByGroup.get(gap.groupName) ?? 0;
        this.missingCountsByGroup.set(gap.groupName, count + 1);
      }
      const direction = this.sortDirection === 'asc' ? 1 : -1;
      this.filteredGroups.sort((a, b) =>
        direction * (this.missingTitlesInGroup(a) - this.missingTitlesInGroup(b)) || a.name.localeCompare(b.name)
      );
    } else if (titleSort !== 'default') {
      // Each group's remaining titles are already sorted. Reorder the groups
      // by their first visible title so hidden titles cannot set their position.
      this.filteredGroups = this.gapView.sortGaps(
        this.filteredGroups.map(group => group.gaps[0]), titleSort, this.ratingSource, this.sortDirection,
      ).map(gap => this.groupByName.get(gap.groupName)!);
    }
    if (this.sortBy === 'default') {
      // Keep the original scan order for card stacks.
      const direction = this.sortDirection === 'desc' ? -1 : 1;
      this.sortedTableGroups = [...this.filteredGroups].sort((a, b) =>
        direction * a.name.localeCompare(b.name, this.i18n.language));
    } else {
      this.sortedTableGroups = this.sortsIndividualTitles(titleSort) ? this.groupSortedTableRows(filtered) : [];
    }
    this.renderLimit = CARD_BATCH_SIZE;
    this.resultEntryCount = this.filteredGroups.reduce((count, group) => count + group.gaps.length, 0);
    this.tablePage = resetPage ? 1 : Math.min(this.tablePage, Math.max(1, Math.ceil(this.resultEntryCount / this.tablePageSize)));
    this.loadDownloaderStatusForResults();
    // The loader checks both the display toggle and the chosen rating source.
    if (!this.imdbRatings.error) this.loadImdbRatings();
  }

  private groupSortedTableRows(sortedRows: Gap[]): GapGroup[] {
    const visible = new Set(this.filteredGroups.flatMap(group => group.gaps));
    const groups: GapGroup[] = [];
    // Preserve sorted runs so each row keeps its group actions without regrouping.
    // The same group can appear again later in the sorted order.
    for (const [position, gap] of sortedRows.entries()) {
      if (!visible.has(gap)) continue;
      const previous = groups.at(-1);
      if (previous?.name === gap.groupName) previous.gaps.push(gap);
      else groups.push({ name: gap.groupName, gaps: [gap], firstPosition: position });
    }
    return groups;
  }

  private loadResultView(type: MediaType): ResultView {
    try { return localStorage.getItem(RESULT_VIEW_KEYS[type]) === 'table' ? 'table' : 'cards'; } catch { return 'cards'; }
  }

  // -- Radarr (movies) / Sonarr (TV) --
  // One generic implementation; the per-integration differences (which service,
  // how a gap is added, eligibility, labels) live in the definition below.

  /** The downloader that applies to the current view (movies → Radarr, TV → Sonarr). */
  get activeDownloader(): Downloader {
    return this.mediaType === 'tv' ? 'sonarr' : 'radarr';
  }

  private downloaderKey(downloader: Downloader, id: number): string {
    return downloader === 'sonarr' ? `${this.tvProvider}:${id}` : String(id);
  }

  private downloaderDef(d: Downloader): DownloaderDef {
    if (d === 'sonarr') {
      return {
        label: 'Sonarr',
        addHint: this.i18n.translate('recommended.addShow'),
        getConfig: () => this.sonarrService.getConfig(),
        ownedKeys: () => this.sonarrService.getLibraryTvdbIds().pipe(
          map(res => [
            ...(res.tvdb_ids || []).map(id => `tvdb:${id}`),
            ...(res.tmdb_ids || []).map(id => `tmdb:${id}`),
          ]),
          catchError(() => of([] as string[]))),
        add: (gap: Gap) => {
          const context = {
            source: this.activeSource, server: this.activeServerName,
            library_names: this.downloaderLibraries,
          };
          return this.tvProvider === 'tmdb'
            ? this.sonarrService.addSeries(gap.tvdbId || 0, gap.name, context, gap.tmdbId)
            : this.sonarrService.addSeries(gap.tvdbId || gap.id, gap.name, context);
        },
        eligible: (gap: Gap) => gap.sonarrEligible,
      };
    }
    return {
      label: 'Radarr',
      addHint: this.i18n.translate('recommended.addMovie'),
      getConfig: () => this.radarrService.getConfig(),
      ownedKeys: () => this.radarrService.getLibraryTmdbIds().pipe(
        map(res => (res.tmdb_ids || []).map(String)), catchError(() => of([] as string[]))),
      add: (gap: Gap) => this.radarrService.addMovie(gap.id, gap.name, parseInt(String(gap.year), 10) || 0, {
        source: this.activeSource, server: this.activeServerName,
        library_names: this.downloaderLibraries,
      }),
      eligible: (gap: Gap) => gap.radarrEligible,
    };
  }

  private readonly downloaderStatusRequested = new Set<Downloader>();

  private loadDownloaderStatusForResults(): void {
    const downloader = this.activeDownloader;
    if (this.showExclusions || this.downloaderStatusRequested.has(downloader)) return;
    const { eligible } = this.downloaderDef(downloader);
    if (!this.filteredGroups.some(group => group.gaps.some(gap => !gap.owned && eligible(gap)))) return;
    this.downloaderStatusRequested.add(downloader);
    this.refreshDownloaderStatus(downloader);
  }

  refreshDownloaderStatus(d: Downloader): void {
    const def = this.downloaderDef(d);
    def.getConfig().pipe(catchError(() => of(null))).subscribe((cfg: any) => {
      const enabled = !!(cfg && cfg.enabled);
      this.downloaders[d].enabled = enabled;
      if (!enabled) return;
      def.ownedKeys().subscribe(keys => {
        const status = this.downloaders[d].status;
        for (const key of keys) {
          if (status.get(key) !== 'sending') status.set(key, 'sent');
        }
      });
    });
  }

  sendToDownloader(gap: Gap, event: Event): void {
    event.stopPropagation();
    event.preventDefault();
    const d = this.activeDownloader;
    const def = this.downloaderDef(d);
    const state = this.downloaders[d];
    if (!gap.id || !state.enabled || !def.eligible(gap)) return;
    const key = this.downloaderKey(d, gap.id);
    if (state.status.get(key) === 'sending') return;
    state.status.set(key, 'sending');
    state.errors.delete(key);
    def.add(gap).subscribe({
      next: () => state.status.set(key, 'sent'),
      error: (err: any) => {
        state.status.set(key, 'error');
        state.errors.set(key, err.error?.error || this.i18n.translate('recommended.sendFailed', { service: def.label }));
      },
    });
  }

  // -- Template helpers for the active downloader --

  get downloaderAddHint(): string {
    return this.downloaderDef(this.activeDownloader).addHint;
  }

  canSendToDownloader(gap: Gap): boolean {
    const d = this.activeDownloader;
    return this.downloaders[d].enabled
      && this.downloaderDef(d).eligible(gap)
      && !gap.owned
      && !this.isIgnored(gap);
  }

  downloaderStatusOf(id: number | undefined): SendState | undefined {
    const downloader = this.activeDownloader;
    return id ? this.downloaders[downloader].status.get(this.downloaderKey(downloader, id)) : undefined;
  }

  downloaderErrorOf(id: number | undefined): string | undefined {
    const downloader = this.activeDownloader;
    return id ? this.downloaders[downloader].errors.get(this.downloaderKey(downloader, id)) : undefined;
  }

  downloaderButtonLabel(id: number | undefined): string {
    const label = this.downloaderDef(this.activeDownloader).label;
    switch (this.downloaderStatusOf(id)) {
      case 'sending': return this.i18n.translate('notifications.sending');
      case 'sent': return this.i18n.translate('recommended.sentTo', { service: label });
      case 'error': return this.i18n.translate('common.retry');
      default: return this.i18n.translate('recommended.sendTo', { service: label });
    }
  }

  downloaderButtonClass(id: number | undefined): string {
    switch (this.downloaderStatusOf(id)) {
      case 'sent': return 'btn-success';
      case 'error': return 'btn-outline-danger';
      default: return 'btn-outline-primary';
    }
  }
}
