import { Component, OnInit, OnDestroy, ViewChild, ElementRef, NgZone } from '@angular/core';
import { of, Subject } from 'rxjs';
import { catchError, debounceTime, distinctUntilChanged, map, switchMap, takeUntil } from 'rxjs/operators';
import { ActiveServerService } from '../../services/active-server.service';
import { ActorService } from '../../services/actor.service';
import { RecommendationService } from '../../services/recommendation.service';
import { PreferencesService } from '../../services/preferences.service';
import { ExportService, ExportFormat } from '../../services/export.service';
import { RadarrService } from '../../services/radarr.service';
import { SonarrService } from '../../services/sonarr.service';
import { TvdbService } from '../../services/tvdb.service';
import { GapViewService, RatingSource, SortDirection } from '../../services/gap-view.service';
import { ImdbRatingsLoader } from '../../services/imdb-ratings-loader';
import { TmdbService, TmdbGenre } from '../../services/tmdb/tmdb.service';
import { Gap } from '../../models/recommendation.model';
import { PersonResult, PersonDetails } from '../../models/actor.model';
import { MediaLibrary } from '../../models/media-server.model';
import { environment } from '../../../environments/environment';

type SendState = 'sending' | 'sent' | 'error';
type MediaType = 'movie' | 'tv';

interface ActorGap extends Gap {
  ownedLibraries?: string[];
  minor: boolean;
}

interface GapGroup {
  name: string;
  gaps: Gap[];
}

/**
 * Actor/actress GAPS (issue #49). Search a performer, then see their owned vs.
 * missing movie/TV filmography. Reuses the Missing view's Gap model, exports,
 * media-specific ignore lists, and Radarr/Sonarr integrations.
 */
@Component({
  selector: 'app-actors',
  templateUrl: './actors.component.html',
  styleUrls: ['./actors.component.scss'],
  standalone: false,
})
export class ActorsComponent implements OnInit, OnDestroy {
  loading = true;
  hasServer = false;
  activeSource: 'plex' | 'jellyfin' | 'emby' = 'plex';
  activeServerName = '';
  downloaderLibraries: string[] = [];

  // Movies or TV shows — the actor's filmography is fetched accordingly.
  mediaType: MediaType = 'movie';
  private allLibraries: MediaLibrary[] = [];
  libraries: MediaLibrary[] = [];
  selectedLibraries: string[] = [];
  private librarySelections: Partial<Record<MediaType, string[]>> = {};

  query = '';
  searching = false;
  searchResults: PersonResult[] = [];
  searchPerformed = false;
  // Trending actors shown as clickable suggestions when the search box is empty.
  popularActors: PersonResult[] = [];
  // When that suggestion list was last built server-side, and when it goes stale
  // (ms epoch for the date pipe); null until loaded. Shown so the user knows how
  // fresh the picks are. `refreshingPopular` guards the manual Refresh button.
  popularRefreshedAt: number | null = null;
  popularNextRefreshAt: number | null = null;
  refreshingPopular = false;
  selectedActor: PersonResult | null = null;

  loadingGaps = false;
  private loadedLibraries: string[] = [];
  private loadedGaps: ActorGap[] = [];
  allGaps: Gap[] = [];
  collectionGroups: GapGroup[] = [];
  filteredGroups: GapGroup[] = [];
  // Progressive rendering — cap cards in the DOM, grow on scroll / "Show more".
  // An actor filmography is usually one big group, so this windows that group.
  private readonly RENDER_CHUNK = 60;
  renderLimit = this.RENDER_CHUNK;
  private renderObserver?: IntersectionObserver;
  ignoredIds: Set<number> = new Set();
  pendingIgnoreGap: Gap | null = null;

  // Primary owned/missing selector — the whole point of the page.
  view: 'all' | 'owned' | 'missing' = 'all';
  // Secondary "Filters" menu toggles (checked = include that category).
  showFuture = true;
  showExclusions = false;
  exclusionCount = 0;
  // Bonus content (featurettes, making-of, "as themselves", undated) is hidden
  // by default; toggling this re-fetches with everything included.
  showMinor = false;
  resultFilter = '';
  missingCount = 0;
  ownedCount = 0;
  errorMessage = '';

  // Where poster/title clicks go. IMDb links route through the backend, which
  // resolves the IMDb ID lazily.
  externalLinkProvider: 'tmdb' | 'imdb' = 'tmdb';
  tvLinkProvider: 'tvdb' | 'imdb' = 'tvdb';

  // Movie IMDb ratings load separately; TV ratings arrive with the credits.
  ratingSource: RatingSource = 'tmdb';
  showImdbRatings = false;
  showTmdbRatings = true;
  readonly imdbRatings = new ImdbRatingsLoader(this.gapView);

  // Fuller profile for the selected actor, shown as a header above the results.
  actorDetails: PersonDetails | null = null;

  // Results sort + genre filter (reuse fields already on each gap).
  sortBy: 'default' | 'rating' | 'votes' | 'year' | 'name' = 'default';
  sortDirection?: SortDirection;
  genreFilter: number | null = null;
  genres: TmdbGenre[] = [];
  availableGenres: TmdbGenre[] = [];

  // Send-to-downloader state. The active downloader follows mediaType:
  // movies → Radarr (by TMDB id), TV → Sonarr (by TheTVDB id).
  downloaderEnabled = false;
  private sendStatus = new Map<number, SendState>();
  private sendErrors = new Map<number, string>();

  private search$ = new Subject<string>();
  private destroy$ = new Subject<void>();
  private mediaChanged$ = new Subject<void>();
  private gapsChanged$ = new Subject<void>();

  constructor(
    private activeServerService: ActiveServerService,
    private actorService: ActorService,
    private recommendationService: RecommendationService,
    private preferencesService: PreferencesService,
    private exportService: ExportService,
    private radarrService: RadarrService,
    private sonarrService: SonarrService,
    private tvdb: TvdbService,
    private gapView: GapViewService,
    private tmdbService: TmdbService,
    private zone: NgZone,
  ) {}

  ngOnInit(): void {
    this.loadIgnored();
    this.refreshDownloaderStatus();

    this.loadGenres();

    this.loadPopular();

    this.preferencesService.load().pipe(catchError(() => of(null))).subscribe((prefs) => {
      if (prefs) {
        this.showFuture = !prefs.hideFutureReleasesByDefault;
        this.externalLinkProvider = prefs.externalLinkProvider || 'tmdb';
        this.tvLinkProvider = prefs.actorTvLinkProvider || 'tvdb';
        this.showImdbRatings = !!prefs.showImdbRatings;
        this.showTmdbRatings = prefs.showTmdbRatings !== false;
        this.ratingSource = prefs.ratingSource === 'imdb' ? 'imdb' : 'tmdb';
      }
      this.detectActiveServer(prefs);
    });

    // Debounced live search as the user types.
    this.search$.pipe(
      debounceTime(350),
      map(q => q.trim()),
      distinctUntilChanged(),
      switchMap((q) => {
        if (q.length < 2) {
          this.searching = false;
          this.searchResults = [];
          this.searchPerformed = false;
          return of([] as PersonResult[]);
        }
        this.searching = true;
        this.searchPerformed = true;
        return this.actorService.searchPeople(q).pipe(
          catchError(() => of([] as PersonResult[])), takeUntil(this.gapsChanged$),
        );
      }),
      takeUntil(this.destroy$),
    ).subscribe((results) => {
      this.searching = false;
      this.searchResults = results;
    });
  }

  ngOnDestroy(): void {
    this.imdbRatings.reset();
    this.renderObserver?.disconnect();
    this.destroy$.next();
    this.destroy$.complete();
  }

  private detectActiveServer(prefs: any): void {
    this.activeServerService.getActive().subscribe((active) => {
      if (active) {
        this.hasServer = true;
        this.activeSource = active.source;
        this.activeServerName = active.server;
        this.allLibraries = active.libraries;
        this.applyLibrarySelection(prefs?.defaultLibrary);
      } else {
        this.hasServer = false;
      }
      this.loading = false;
    });
  }

  /** Pick the libraries matching the current mediaType and seed the selection. */
  private applyLibrarySelection(defaultLibrary?: string): void {
    const types = this.mediaType === 'tv' ? ['show', 'tvshows'] : ['movie', 'movies'];
    this.libraries = this.allLibraries.filter(l => types.includes(l.type));
    const saved = this.librarySelections[this.mediaType]?.filter(name => this.libraries.some(l => l.title === name));
    if (saved?.length) {
      this.selectedLibraries = [...saved];
    } else if (defaultLibrary && this.libraries.some(l => l.title === defaultLibrary)) {
      this.selectedLibraries = [defaultLibrary];
    } else {
      // Default to cross-checking ownership across every matching library.
      this.selectedLibraries = this.libraries.map(l => l.title);
    }
  }

  setMediaType(type: MediaType): void {
    if (this.mediaType === type) return;
    this.librarySelections[this.mediaType] = [...this.selectedLibraries];
    this.mediaChanged$.next();
    this.gapsChanged$.next();
    this.pendingIgnoreGap = null;
    this.mediaType = type;
    this.showExclusions = false;
    this.downloaderLibraries = [];
    this.genreFilter = null;
    this.resultFilter = '';
    this.loadGenres();
    this.applyLibrarySelection();
    this.loadIgnored();
    this.loadPopular();  // suggestions follow the tab (movie vs TV casts)
    this.refreshDownloaderStatus();
    // Keep the current actor and just re-fetch their results for the new type;
    // only the gaps differ, not the chosen person or the search box.
    if (this.selectedActor) {
      this.selectActor(this.selectedActor);
    }
  }

  /** Load the empty-state suggestions for the active tab (best-effort).
   * `force` bypasses the server cache (the manual Refresh button). */
  private loadPopular(force = false): void {
    this.refreshingPopular = force;
    if (!force) {
      this.popularActors = [];
      this.popularRefreshedAt = null;
      this.popularNextRefreshAt = null;
    }
    this.actorService.getPopular(this.mediaType, force)
      .pipe(catchError(() => of({ people: [] as PersonResult[], refreshedAt: null, nextRefreshAt: null })),
        takeUntil(this.mediaChanged$), takeUntil(this.destroy$))
      .subscribe(res => {
        this.popularActors = res.people;
        // Backend sends seconds; the date pipe wants milliseconds.
        this.popularRefreshedAt = res.refreshedAt != null ? res.refreshedAt * 1000 : null;
        this.popularNextRefreshAt = res.nextRefreshAt != null ? res.nextRefreshAt * 1000 : null;
        this.refreshingPopular = false;
      });
  }

  /** Rebuild the popular-actor suggestions now, ignoring the cache TTL. */
  refreshPopular(): void {
    if (this.refreshingPopular) return;
    this.loadPopular(true);
  }

  private loadIgnored(): void {
    this.ignoredIds = new Set();
    const src$ = this.mediaType === 'tv' ? this.tvdb.getIgnored() : this.recommendationService.getIgnored();
    src$.pipe(catchError(() => of([])), takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe(ids => {
      this.ignoredIds = new Set(ids);
      this.applyFilter();
    });
  }

  private loadGenres(): void {
    this.genres = [];
    this.availableGenres = [];
    this.tmdbService.getGenres(this.mediaType).pipe(
      catchError(() => of([] as TmdbGenre[])), takeUntil(this.mediaChanged$), takeUntil(this.destroy$),
    ).subscribe(genres => {
      this.genres = genres;
      this.availableGenres = this.gapView.availableGenres(this.allGaps, genres);
    });
  }

  // -- Library selection (which libraries count as "owned") --

  toggleLibrarySelection(libTitle: string): void {
    const idx = this.selectedLibraries.indexOf(libTitle);
    if (idx >= 0) {
      if (this.selectedLibraries.length === 1) return;
      this.selectedLibraries.splice(idx, 1);
    } else {
      this.selectedLibraries.push(libTitle);
    }
    if (!this.selectedActor || this.loadingGaps) return;

    // A newly selected library may be outside the current response.
    if (this.selectedLibraries.every(name => this.loadedLibraries.includes(name))
        && this.loadedGaps.every(gap => !gap.owned || gap.ownedLibraries)) {
      this.applyLibraryOwnership();
    } else {
      this.loadActorGaps(this.selectedActor);
    }
  }

  private applyLibraryOwnership(): void {
    this.downloaderLibraries = [...this.selectedLibraries];
    this.allGaps = this.loadedGaps.filter(gap => {
      if (gap.ownedLibraries) {
        gap.owned = gap.ownedLibraries.some(name => this.isLibrarySelected(name));
      }
      // The server keeps owned minor credits even when the toggle is off.
      return gap.owned || !gap.minor || this.showMinor;
    });
    this.applyFilter();
  }

  isLibrarySelected(libTitle: string): boolean {
    return this.selectedLibraries.includes(libTitle);
  }

  // -- Search & selection --

  onQueryChange(): void {
    this.search$.next(this.query);
  }

  selectActor(actor: PersonResult): void {
    this.loadActorGaps(actor);
  }

  /** Refresh the current actor's credits and library ownership. */
  private loadActorGaps(actor: PersonResult): void {
    this.gapsChanged$.next();
    this.imdbRatings.reset();
    this.searching = false;
    this.selectedActor = actor;
    this.searchResults = [];
    this.loadingGaps = true;
    this.loadedLibraries = [];
    this.loadedGaps = [];
    this.allGaps = [];
    this.collectionGroups = [];
    this.filteredGroups = [];
    this.errorMessage = '';
    this.actorDetails = null;

    const libs = this.selectedLibraries.length ? [...this.selectedLibraries] : this.libraries.map(l => l.title);
    this.downloaderLibraries = [...libs];
    // TV gaps bundle IMDb ratings in the response; movies load them separately.
    const wantTvImdb = this.mediaType === 'tv' && (this.showImdbRatings || this.sortBy === 'rating' || this.sortBy === 'votes');
    this.actorService.getActorGaps(actor.id, libs, this.activeSource, true, this.showMinor, this.mediaType, wantTvImdb)
      .pipe(takeUntil(this.gapsChanged$), takeUntil(this.destroy$)).subscribe({
      next: (res) => {
        this.actorDetails = res.actor;
        this.loadedLibraries = libs;
        this.loadedGaps = this.normalizeGaps(res.gaps);
        this.applyLibraryOwnership();
        this.loadingGaps = false;
        this.loadImdbRatings();
      },
      error: (err) => {
        this.errorMessage = err.error?.error || "Failed to load this actor's filmography.";
        this.loadingGaps = false;
      },
    });
  }

  clearActor(): void {
    this.gapsChanged$.next();
    this.imdbRatings.reset();
    this.searching = false;
    this.pendingIgnoreGap = null;
    this.loadingGaps = false;
    this.selectedActor = null;
    this.showExclusions = false;
    this.actorDetails = null;
    this.loadedLibraries = [];
    this.loadedGaps = [];
    this.allGaps = [];
    this.collectionGroups = [];
    this.filteredGroups = [];
    this.resultFilter = '';
    this.errorMessage = '';
    // Reset the search box so a fresh search starts clean (issue #52).
    this.query = '';
    this.search$.next('');
    this.searchResults = [];
    this.searchPerformed = false;
  }

  private normalizeGaps(raw: any[]): ActorGap[] {
    if (!Array.isArray(raw)) return [];
    const groupName = this.selectedActor?.name ?? 'Filmography';
    if (this.mediaType === 'tv') {
      return raw.map(g => ({
        id: g.tvdbId || g.tmdbId,
        tvdbId: g.tvdbId || undefined,
        name: g.name,
        year: g.year,
        releaseDate: g.releaseDate,
        posterUrl: g.posterUrl ?? null,
        overview: g.overview || '',
        groupName,
        owned: !!g.owned,
        ownedLibraries: g.ownedLibraries,
        minor: !!g.minor,
        tmdbId: g.tmdbId,
        imdbId: g.imdbId || undefined,
        externalUrl: this.tvExternalUrl(g.tmdbId, g.imdbId, g.tvdbId),
        radarrEligible: false,
        sonarrEligible: !!g.tvdbId,
        imdbRating: g.imdbRating || undefined,
        imdbVotes: g.imdbVotes || undefined,
        genreIds: g.genreIds || [],
        popularity: g.popularity || 0,
      }));
    }
    return raw.map(g => ({
      id: g.tmdbId,
      name: g.name,
      year: g.year,
      releaseDate: g.releaseDate,
      posterUrl: g.posterUrl ?? null,
      overview: g.overview || '',
      groupName,
      owned: !!g.owned,
      ownedLibraries: g.ownedLibraries,
      minor: !!g.minor,
      externalUrl: this.movieExternalUrl(g.tmdbId),
      radarrEligible: !!g.tmdbId,
      sonarrEligible: false,
      tmdbRating: g.voteAverage > 0 ? g.voteAverage : undefined,
      tmdbVotes: g.voteCount || undefined,
      genreIds: g.genreIds || [],
      popularity: g.popularity || 0,
    }));
  }

  /** Build the poster/title link for a movie, honoring the IMDb preference. */
  private movieExternalUrl(tmdbId: number | null | undefined): string {
    if (!tmdbId) return '';
    return this.externalLinkProvider === 'imdb'
      ? `${environment.apiUrl}/tmdb/movie/${tmdbId}/imdb`
      : `https://www.themoviedb.org/movie/${tmdbId}`;
  }

  /** Prefer TV providers; TMDB is a fallback only when neither ID is known. */
  private tvExternalUrl(tmdbId: number | null | undefined, imdbId: string | null | undefined, tvdbId?: number): string {
    if (this.tvLinkProvider === 'imdb' && imdbId) return `https://www.imdb.com/title/${imdbId}/`;
    if (tvdbId) return `https://thetvdb.com/dereferrer/series/${tvdbId}`;
    if (imdbId) return `https://www.imdb.com/title/${imdbId}/`;
    if (tmdbId) return `https://www.themoviedb.org/tv/${tmdbId}`;
    return '';
  }

  /**
   * Recompute links and remember independent movie and TV provider choices.
   */
  readonly movieLinkOptions = [{ value: 'tmdb', label: 'TMDB' }, { value: 'imdb', label: 'IMDb' }];
  readonly tvLinkOptions = [{ value: 'tvdb', label: 'TheTVDB' }, { value: 'imdb', label: 'IMDb' }];

  setResultLinkProvider(provider: 'tmdb' | 'imdb' | 'tvdb'): void {
    if (this.mediaType === 'tv' && provider !== 'tmdb') this.tvLinkProvider = provider;
    if (this.mediaType === 'movie' && provider !== 'tvdb') this.externalLinkProvider = provider;
    this.onLinkProviderChange();
  }

  onLinkProviderChange(): void {
    for (const gap of this.loadedGaps) {
      gap.externalUrl = this.mediaType === 'tv'
        ? this.tvExternalUrl(gap.tmdbId, gap.imdbId, gap.tvdbId)
        : this.movieExternalUrl(gap.id);
    }
    this.preferencesService.save(this.mediaType === 'tv'
      ? { actorTvLinkProvider: this.tvLinkProvider } : { externalLinkProvider: this.externalLinkProvider })
      .subscribe({ next: () => {}, error: () => {} });
  }

  // -- Filters --

  get effectiveRatingSource(): RatingSource { return this.mediaType === 'tv' ? 'imdb' : this.ratingSource; }

  onRatingSourceChange(source: RatingSource): void {
    this.ratingSource = source;
    this.preferencesService.save({ ratingSource: source }).subscribe({ error: () => {} });
    this.applyFilter();
    this.loadImdbRatings();
  }

  onSortChange(): void {
    if (this.mediaType === 'tv' && this.selectedActor && (this.sortBy === 'rating' || this.sortBy === 'votes')) {
      this.loadActorGaps(this.selectedActor);
    } else {
      this.applyFilter();
    }
  }

  onFilterChange(): void { this.applyFilter(); }

  /** Persist the per-provider rating toggles so they stick as the new default. */
  onRatingPrefsChange(): void {
    this.preferencesService.save(this.mediaType === 'tv'
      ? { showImdbRatings: this.showImdbRatings }
      : { showImdbRatings: this.showImdbRatings, showTmdbRatings: this.showTmdbRatings }
    ).subscribe({ next: () => {}, error: () => {} });
    if (this.mediaType === 'tv' && this.showImdbRatings && this.selectedActor) {
      this.loadActorGaps(this.selectedActor);
    }
    this.applyFilter();
    this.loadImdbRatings();
  }

  loadImdbRatings(retry = false): void {
    if (this.mediaType !== 'movie' || (!this.showImdbRatings && this.ratingSource !== 'imdb')) return;
    this.imdbRatings.load(this.allGaps, () => {
      this.applyFilter();
    }, retry);
  }

  setView(view: 'all' | 'owned' | 'missing'): void {
    this.showExclusions = false;
    this.view = view;
    this.applyFilter();
  }

  // Including bonus content changes what the backend returns, so re-fetch.
  onShowMinorChange(): void {
    if (this.selectedActor) this.selectActor(this.selectedActor);
  }

  // Mirrors recommended.component's isFutureRelease.
  isFutureRelease(gap: Gap): boolean {
    const today = new Date().toISOString().slice(0, 10);
    if (gap.releaseDate) return gap.releaseDate > today;
    const year = parseInt(String(gap.year), 10);
    return year ? year > new Date().getFullYear() : false;
  }

  isIgnored(gap: Gap): boolean {
    return this.canIgnore(gap) && this.ignoredIds.has(gap.id);
  }

  canIgnore(gap: Gap): boolean {
    return this.mediaType === 'movie' || !!gap.tvdbId;
  }

  // trackBy so the gap grid reuses DOM nodes instead of re-creating every card
  // each change-detection cycle.
  trackByGroupName(_index: number, group: GapGroup): string {
    return group.name;
  }

  trackByGapId(_index: number, gap: Gap): string {
    return this.mediaType === 'tv' ? `tv:${gap.tmdbId}` : `movie:${gap.id}`;
  }

  // Memoized windowed view of filteredGroups capped at renderLimit cards (see
  // the recommended component for the rationale).
  private _visibleRef: GapGroup[] | null = null;
  private _visibleLimit = -1;
  private _visibleGroups: GapGroup[] = [];
  private _hasMore = false;

  get visibleGroups(): GapGroup[] {
    if (this.filteredGroups !== this._visibleRef || this.renderLimit !== this._visibleLimit) {
      this._visibleRef = this.filteredGroups;
      this._visibleLimit = this.renderLimit;
      const out: GapGroup[] = [];
      let shown = 0;
      let total = 0;
      for (const group of this.filteredGroups) total += group.gaps.length;
      for (const group of this.filteredGroups) {
        if (shown >= this.renderLimit) break;
        const room = this.renderLimit - shown;
        if (group.gaps.length <= room) {
          out.push(group);
          shown += group.gaps.length;
        } else {
          out.push({ ...group, gaps: group.gaps.slice(0, room) });
          shown += room;
        }
      }
      this._visibleGroups = out;
      this._hasMore = shown < total;
    }
    return this._visibleGroups;
  }

  get hasMoreToRender(): boolean {
    this.visibleGroups;
    return this._hasMore;
  }

  loadMore(): void {
    this.renderLimit += this.RENDER_CHUNK;
  }

  @ViewChild('renderSentinel') set renderSentinel(el: ElementRef<HTMLElement> | undefined) {
    this.renderObserver?.disconnect();
    if (!el) return;
    this.renderObserver = new IntersectionObserver(
      entries => {
        if (entries.some(e => e.isIntersecting)) {
          this.zone.run(() => this.loadMore());
        }
      },
      { rootMargin: '600px' },
    );
    this.renderObserver.observe(el.nativeElement);
  }

  applyFilter(): void {
    const query = this.resultFilter.trim().toLowerCase();
    const exclusions = this.allGaps.filter(gap => this.isIgnored(gap) && gap.name.toLowerCase().includes(query));
    this.exclusionCount = exclusions.length;
    let filtered = this.showExclusions ? exclusions : this.allGaps.filter(g => !this.isIgnored(g));
    if (!this.showExclusions && this.view === 'owned') {
      filtered = filtered.filter(g => g.owned);
    } else if (!this.showExclusions && this.view === 'missing') {
      filtered = filtered.filter(g => !g.owned);
    }

    if (!this.showExclusions && !this.showFuture) {
      filtered = filtered.filter(g => g.owned || !this.isFutureRelease(g));
    }

    const matchesGenre = (g: Gap) => this.genreFilter == null || (g.genreIds || []).includes(this.genreFilter);
    this.ownedCount = this.allGaps.filter(g => g.owned && matchesGenre(g)).length;
    this.missingCount = this.allGaps.filter(g =>
      !g.owned
      && !this.isIgnored(g)
      && (this.showFuture || !this.isFutureRelease(g))
      && matchesGenre(g)
    ).length;

    if (!this.showExclusions && this.genreFilter != null) {
      filtered = filtered.filter(g => (g.genreIds || []).includes(this.genreFilter as number));
    }
    filtered = this.gapView.sortGaps(filtered, this.sortBy, this.effectiveRatingSource, this.sortDirection);

    const groups = new Map<string, Gap[]>();
    for (const gap of filtered) {
      if (!groups.has(gap.groupName)) groups.set(gap.groupName, []);
      groups.get(gap.groupName)!.push(gap);
    }
    this.collectionGroups = Array.from(groups.entries()).map(([name, gaps]) => ({ name, gaps }));
    this.availableGenres = this.gapView.availableGenres(this.allGaps, this.genres);

    this.filteredGroups = !query
      ? this.collectionGroups
      : this.collectionGroups
          .map(group => ({
            name: group.name,
            gaps: group.gaps.filter(g => g.name.toLowerCase().includes(query)),
          }))
          .filter(group => group.gaps.length > 0);
    // Index full groups by name for per-group actions, and reset the window.
    this.groupByName = new Map(this.filteredGroups.map(g => [g.name, g]));
    this.renderLimit = this.RENDER_CHUNK;
  }

  // -- Ignore (movies → shared ignored_movies list; TV → TheTVDB ignore list) --

  private ignoreAdd(id: number) {
    return this.mediaType === 'tv' ? this.tvdb.addIgnored(id) : this.recommendationService.addIgnored(id);
  }
  private ignoreRemove(id: number) {
    return this.mediaType === 'tv' ? this.tvdb.removeIgnored(id) : this.recommendationService.removeIgnored(id);
  }
  private ignoreAddBulk(ids: number[]) {
    return this.mediaType === 'tv' ? this.tvdb.addIgnoredBulk(ids) : this.recommendationService.addIgnoredBulk(ids);
  }
  private ignoreRemoveBulk(ids: number[]) {
    return this.mediaType === 'tv' ? this.tvdb.removeIgnoredBulk(ids) : this.recommendationService.removeIgnoredBulk(ids);
  }

  toggleIgnore(gap: Gap, event: Event): void {
    event.stopPropagation();
    if (!this.canIgnore(gap)) return;
    if (this.ignoredIds.has(gap.id)) {
      this.ignoredIds.delete(gap.id);
      this.ignoreRemove(gap.id).pipe(takeUntil(this.mediaChanged$), takeUntil(this.destroy$))
        .subscribe({ error: () => { this.ignoredIds.add(gap.id); this.applyFilter(); } });
      this.applyFilter();
      return;
    }

    this.pendingIgnoreGap = gap;
  }

  get ignoreConfirmationMessage(): string {
    return this.pendingIgnoreGap
      ? `Are you sure you want to ignore "${this.pendingIgnoreGap.name}"?`
      : '';
  }

  onIgnoreConfirm(): void {
    const gap = this.pendingIgnoreGap;
    this.pendingIgnoreGap = null;
    if (!gap || !this.canIgnore(gap) || this.ignoredIds.has(gap.id)) return;

    this.ignoredIds.add(gap.id);
    this.ignoreAdd(gap.id).pipe(takeUntil(this.mediaChanged$), takeUntil(this.destroy$))
      .subscribe({ error: () => { this.ignoredIds.delete(gap.id); this.applyFilter(); } });
    this.applyFilter();
  }

  onIgnoreCancel(): void {
    this.pendingIgnoreGap = null;
  }

  // Windowed rendering may hand a partial group to the template; resolve the
  // full group by name so per-group actions cover every card, not just visible.
  private groupByName = new Map<string, GapGroup>();
  private fullGroupOf(group: GapGroup): GapGroup {
    return this.groupByName.get(group.name) ?? group;
  }

  ignoreAll(group: GapGroup, event: Event): void {
    event.stopPropagation();
    const ids = this.fullGroupOf(group).gaps.filter(g => !g.owned && this.canIgnore(g) && !this.isIgnored(g)).map(g => g.id);
    if (!ids.length) return;
    for (const id of ids) this.ignoredIds.add(id);
    this.ignoreAddBulk(ids).pipe(takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe({
      error: () => { for (const id of ids) this.ignoredIds.delete(id); this.applyFilter(); },
    });
    this.applyFilter();
  }

  unignoreAll(group: GapGroup, event: Event): void {
    event.stopPropagation();
    const ids = this.fullGroupOf(group).gaps.filter(g => this.isIgnored(g)).map(g => g.id);
    if (!ids.length) return;
    for (const id of ids) this.ignoredIds.delete(id);
    this.ignoreRemoveBulk(ids).pipe(takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe({
      error: () => { for (const id of ids) this.ignoredIds.add(id); this.applyFilter(); },
    });
    this.applyFilter();
  }

  hasUnignoredGaps(group: GapGroup): boolean {
    return this.fullGroupOf(group).gaps.some(g => !g.owned && this.canIgnore(g) && !this.isIgnored(g));
  }

  exportResults(format: ExportFormat): void {
    const gaps = this.filteredGroups.flatMap(g => g.gaps);
    this.exportService.exportGaps(gaps, format).catch(() => {});
  }

  // -- Send to Radarr (movies) / Sonarr (TV) --

  /** The downloader label for the active media type. */
  get downloaderName(): string {
    return this.mediaType === 'tv' ? 'Sonarr' : 'Radarr';
  }

  refreshDownloaderStatus(): void {
    this.downloaderEnabled = false;
    this.sendStatus.clear();
    this.sendErrors.clear();
    if (this.mediaType === 'tv') {
      this.sonarrService.getConfig().pipe(catchError(() => of(null)), takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe((cfg: any) => {
        this.downloaderEnabled = !!(cfg && cfg.enabled);
        if (!this.downloaderEnabled) return;
        this.sonarrService.getLibraryTvdbIds().pipe(
          map(res => res.tvdb_ids || []), catchError(() => of([] as number[])),
          takeUntil(this.mediaChanged$), takeUntil(this.destroy$),
        ).subscribe(ids => this.markSent(ids));
      });
    } else {
      this.radarrService.getConfig().pipe(catchError(() => of(null)), takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe((cfg: any) => {
        this.downloaderEnabled = !!(cfg && cfg.enabled);
        if (!this.downloaderEnabled) return;
        this.radarrService.getLibraryTmdbIds().pipe(
          map(res => res.tmdb_ids || []), catchError(() => of([] as number[])),
          takeUntil(this.mediaChanged$), takeUntil(this.destroy$),
        ).subscribe(ids => this.markSent(ids));
      });
    }
  }

  private markSent(ids: number[]): void {
    for (const id of ids) {
      if (this.sendStatus.get(id) !== 'sending') this.sendStatus.set(id, 'sent');
    }
  }

  canSend(gap: Gap): boolean {
    const eligible = this.mediaType === 'tv' ? gap.sonarrEligible : gap.radarrEligible;
    return this.downloaderEnabled && eligible && !gap.owned && !this.isIgnored(gap);
  }

  send(gap: Gap, event: Event): void {
    event.stopPropagation();
    event.preventDefault();
    if (!gap.id || !this.canSend(gap)) return;
    if (this.sendStatus.get(gap.id) === 'sending') return;
    this.sendStatus.set(gap.id, 'sending');
    this.sendErrors.delete(gap.id);

    const add$ = this.mediaType === 'tv'
      ? this.sonarrService.addSeries(gap.id, gap.name, {
        source: this.activeSource, server: this.activeServerName,
        library_names: this.downloaderLibraries,
      })
      : this.radarrService.addMovie(gap.id, gap.name, parseInt(String(gap.year), 10) || 0, {
        source: this.activeSource, server: this.activeServerName,
        library_names: this.downloaderLibraries,
      });
    add$.pipe(takeUntil(this.mediaChanged$), takeUntil(this.destroy$)).subscribe({
      next: () => this.sendStatus.set(gap.id, 'sent'),
      error: (err: any) => {
        this.sendStatus.set(gap.id, 'error');
        this.sendErrors.set(gap.id, err.error?.error || `Failed to add to ${this.downloaderName}`);
      },
    });
  }

  sendStatusOf(id: number | undefined): SendState | undefined {
    return id ? this.sendStatus.get(id) : undefined;
  }
  sendErrorOf(id: number | undefined): string | undefined {
    return id ? this.sendErrors.get(id) : undefined;
  }
  sendButtonLabel(id: number | undefined): string {
    switch (this.sendStatusOf(id)) {
      case 'sending': return 'Sending...';
      case 'sent': return `In ${this.downloaderName}`;
      case 'error': return 'Retry';
      default: return `Send to ${this.downloaderName}`;
    }
  }
  sendButtonClass(id: number | undefined): string {
    switch (this.sendStatusOf(id)) {
      case 'sent': return 'btn-success';
      case 'error': return 'btn-outline-danger';
      default: return 'btn-outline-primary';
    }
  }
}
