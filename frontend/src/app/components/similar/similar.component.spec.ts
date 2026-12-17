import { DiscoveryHeaderComponent } from '../discovery-header/discovery-header.component';
import { ComponentFixture, TestBed, fakeAsync, tick } from '@angular/core/testing';
import { FormsModule } from '@angular/forms';
import { RouterTestingModule } from '@angular/router/testing';
import { of, Subject, throwError } from 'rxjs';
import { SimilarComponent } from './similar.component';
import { ActiveServerService, ActiveServer } from '../../services/active-server.service';
import { LibraryService } from '../../services/library.service';
import { PreferencesService, DEFAULT_PREFERENCES } from '../../services/preferences.service';
import { TranslatePipe } from '../../pipes/translate.pipe';
import { RecommendationService } from '../../services/recommendation.service';
import { SonarrService } from '../../services/sonarr.service';
import { Show } from '../../models/show.model';
import { RadarrService } from '../../services/radarr.service';
import { GapViewService } from '../../services/gap-view.service';
import { Movie } from '../../models/movie.model';
import { Gap } from '../../models/recommendation.model';
import { CompactNumberPipe } from '../../pipes/compact-number.pipe';

describe('SimilarComponent', () => {
  let component: SimilarComponent;
  let fixture: ComponentFixture<SimilarComponent>;
  let activeServerService: jasmine.SpyObj<ActiveServerService>;
  let libraryService: jasmine.SpyObj<LibraryService>;
  let recommendationService: jasmine.SpyObj<RecommendationService>;
  let preferencesService: jasmine.SpyObj<PreferencesService>;
  let sonarrService: jasmine.SpyObj<SonarrService>;
  let gapView: jasmine.SpyObj<GapViewService>;
  const librarySelectionsKey = 'gaps2.similar.librarySelections';

  const seed: Movie = {
    name: 'Alien',
    year: 1979,
    overview: '',
    posterUrl: '',
    tmdbId: 348,
  };

  beforeEach(async () => {
    localStorage.removeItem(librarySelectionsKey);
    activeServerService = jasmine.createSpyObj<ActiveServerService>('ActiveServerService', ['getActive']);
    libraryService = jasmine.createSpyObj<LibraryService>('LibraryService', ['getMovies', 'getShows']);
    preferencesService = jasmine.createSpyObj<PreferencesService>('PreferencesService', ['load', 'save']);
    recommendationService = jasmine.createSpyObj<RecommendationService>('RecommendationService', ['getSimilarMovies', 'getSimilarShows']);
    gapView = jasmine.createSpyObj<GapViewService>(
      'GapViewService',
      ['ratingOf', 'votesOf', 'sortGaps', 'applyImdbRatings'],
    );
    const radarrService = jasmine.createSpyObj<RadarrService>(
      'RadarrService',
      ['getConfig', 'getLibraryTmdbIds', 'addMovie'],
    );

    sonarrService = jasmine.createSpyObj<SonarrService>('SonarrService', ['getConfig', 'getLibraryTvdbIds', 'addSeries', 'getRootFolders']);
    sonarrService.getConfig.and.returnValue(of({ enabled: false } as any));
    sonarrService.getLibraryTvdbIds.and.returnValue(of({ tvdb_ids: [] }));
    sonarrService.getRootFolders.and.returnValue(of([]));
    sonarrService.addSeries.and.returnValue(of({ message: 'Added' }));
    libraryService.getShows.and.returnValue(of({ shows: [] }));
    recommendationService.getSimilarShows.and.returnValue(of([]));

    const active: ActiveServer = {
      source: 'plex',
      typeLabel: 'Plex',
      server: 'Test Plex',
      libraries: [
        { title: 'Movies', type: 'movie' },
        { title: '4K Movies', type: 'movie' },
        { title: 'TV', type: 'show' },
        { title: 'TV 4K', type: 'tvshows' },
      ],
      response: {
        server: 'Test Plex',
        token: '',
        libraries: [
          { title: 'Movies', type: 'movie' },
          { title: '4K Movies', type: 'movie' },
        ],
      },
    };
    activeServerService.getActive.and.returnValue(of(active));
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES, defaultLibrary: 'Movies' }));
    preferencesService.save.and.returnValue(of({ ...DEFAULT_PREFERENCES }));
    const sorting = new GapViewService(null);
    gapView.ratingOf.and.callFake((gap, source) => sorting.ratingOf(gap, source));
    gapView.votesOf.and.callFake((gap, source) => sorting.votesOf(gap, source));
    gapView.sortGaps.and.callFake((gaps, sort, source, direction) => sorting.sortGaps(gaps, sort, source, direction));
    gapView.applyImdbRatings.and.returnValue(of(undefined));
    libraryService.getMovies.and.returnValue(of({ movies: [seed] }));
    radarrService.getConfig.and.returnValue(of({ enabled: false } as any));
    recommendationService.getSimilarMovies.and.returnValue(of([]));

    await TestBed.configureTestingModule({
      imports: [DiscoveryHeaderComponent, FormsModule, RouterTestingModule, TranslatePipe],
      declarations: [SimilarComponent, CompactNumberPipe],
      providers: [
        { provide: ActiveServerService, useValue: activeServerService },
        { provide: LibraryService, useValue: libraryService },
        { provide: PreferencesService, useValue: preferencesService },
        { provide: RecommendationService, useValue: recommendationService },
        { provide: SonarrService, useValue: sonarrService },
        { provide: RadarrService, useValue: radarrService },
        { provide: GapViewService, useValue: gapView },
      ],
    }).compileComponents();

    fixture = TestBed.createComponent(SimilarComponent);
    component = fixture.componentInstance;
  });

  afterEach(() => localStorage.removeItem(librarySelectionsKey));

  it('displays library failures instead of silently showing an empty library', () => {
    libraryService.getMovies.and.returnValue(throwError(() => ({ error: { error: 'Server offline' } })));
    fixture.detectChanges();
    expect(component.errorMessage).toBe('Server offline');
    expect(component.loadingMovies).toBeFalse();
  });

  it('uses a placeholder when a seed or recommendation poster fails to load', () => {
    libraryService.getMovies.and.returnValue(of({ movies: [{ ...seed, posterUrl: '/broken-seed.jpg' }] }));
    recommendationService.getSimilarMovies.and.returnValue(of([
      { tmdbId: 2, name: 'Similar Movie', year: 2000, posterUrl: '/broken-recommendation.jpg' },
    ] as any));
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    page.querySelector('.seed-card .rec-poster')!.dispatchEvent(new Event('error'));
    fixture.detectChanges();
    expect(page.querySelector('.seed-card .rec-poster-placeholder')).not.toBeNull();

    page.querySelector<HTMLButtonElement>('.seed-card')!.click();
    fixture.detectChanges();
    page.querySelector('.rec-card .rec-poster')!.dispatchEvent(new Event('error'));
    fixture.detectChanges();
    expect(page.querySelector('.rec-card .rec-poster-placeholder')).not.toBeNull();
  });

  it('applies shared rating and sort controls without losing TMDB relevance', async () => {
    recommendationService.getSimilarMovies.and.returnValue(of([
      { tmdbId: 2, name: 'Older', year: 2000, voteAverage: 5, voteCount: 200 },
      { tmdbId: 3, name: 'Newer', year: 2020, voteAverage: 8, voteCount: 200 },
    ] as any));
    fixture.detectChanges();
    component.selectMovie(seed);
    fixture.detectChanges();
    await fixture.whenStable();
    const toolbar = fixture.nativeElement.querySelector('app-discovery-header:not([section="intro"])');
    const sort = toolbar.querySelector('.result-sort');
    expect(sort.value).toBe('relevance');
    sort.value = 'year';
    sort.dispatchEvent(new Event('change'));
    expect(component.filteredSimilar.map(g => g.id)).toEqual([3, 2]);
    fixture.detectChanges();
    await fixture.whenStable();
    const direction = toolbar.querySelector('[aria-label="Sort direction"]');
    direction.value = 'asc';
    direction.dispatchEvent(new Event('change'));
    expect(component.sortDirection).toBe('asc');
    expect(component.filteredSimilar.map(g => g.id)).toEqual([2, 3]);
    const minimum = toolbar.querySelector('#similarMinRating');
    minimum.value = '6';
    minimum.dispatchEvent(new Event('input'));
    expect(component.minRating).toBe(6);
    expect(component.filteredSimilar.map(g => g.id)).toEqual([3]);
  });

  it('ignores library results from a previous selection', () => {
    const pending = new Subject<any>();
    libraryService.getMovies.and.returnValue(pending);
    fixture.detectChanges();
    component.selectedLibraries = [];
    component.loadMovies();
    pending.next({ movies: [seed] });
    expect(component.movies).toEqual([]);
  });

  it('does not resurrect results after clearing a pending similar lookup', () => {
    const pending = new Subject<any>();
    recommendationService.getSimilarMovies.and.returnValue(pending);
    component.selectMovie(seed);
    component.clearResults();
    pending.next([{ tmdbId: 2, name: 'Old result' }]);
    expect(component.allSimilar).toEqual([]);
    expect(component.loadingSimilar).toBeFalse();
  });

  it('honors the global IMDb link preference', () => {
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES, externalLinkProvider: 'imdb' }));
    recommendationService.getSimilarMovies.and.returnValue(of([{ tmdbId: 2, name: 'Similar title' }] as any));
    fixture.detectChanges();
    component.selectMovie(seed);
    expect(component.allSimilar[0].externalUrl).toBe('/api/tmdb/movie/2/imdb');
  });

  it('loads IMDb automatically for new results when the preference is enabled', () => {
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES, showImdbRatings: true }));
    recommendationService.getSimilarMovies.and.returnValue(of([{ tmdbId: 2, name: 'Similar title' }] as any));
    const pending = new Subject<void>();
    gapView.applyImdbRatings.and.returnValue(pending);
    fixture.detectChanges();
    component.selectMovie(seed);
    fixture.detectChanges();

    expect(gapView.applyImdbRatings).toHaveBeenCalledOnceWith(component.allSimilar, { suppressErrors: false });
    expect(component.imdbRatings.loading).toBeTrue();
    expect(fixture.nativeElement.querySelectorAll('.rec-card').length).toBe(1);
    expect(fixture.nativeElement.textContent).toContain('Loading IMDb ratings');
    pending.next();
    expect(component.imdbRatings.loading).toBeFalse();
  });

  it('loads ratings when enabled and reuses them after toggling off and on', () => {
    recommendationService.getSimilarMovies.and.returnValue(of([{ tmdbId: 2, name: 'Similar title' }] as any));
    component.selectMovie(seed);
    expect(gapView.applyImdbRatings).not.toHaveBeenCalled();
    component.showImdbRatings = true;
    component.onRatingPrefsChange();
    component.showImdbRatings = false;
    component.onRatingPrefsChange();
    component.showImdbRatings = true;
    component.onRatingPrefsChange();
    expect(gapView.applyImdbRatings).toHaveBeenCalledTimes(1);
    expect(preferencesService.save).toHaveBeenCalledWith({ showImdbRatings: true, showTmdbRatings: true });
  });

  it('keeps IMDb and TMDB links available without loading ratings', () => {
    recommendationService.getSimilarMovies.and.returnValue(of([{ tmdbId: 2, name: 'Similar title' }] as any));
    fixture.detectChanges();
    component.showImdbRatings = false;
    component.showTmdbRatings = false;
    component.selectMovie(seed);
    fixture.detectChanges();

    const imdbLink: HTMLAnchorElement = fixture.nativeElement.querySelector('.rating-chip.imdb');
    const tmdbLink: HTMLAnchorElement = fixture.nativeElement.querySelector('.rating-chip.tmdb');
    expect(imdbLink.getAttribute('href')).toBe('/api/tmdb/movie/2/imdb');
    expect(tmdbLink.href).toBe('https://www.themoviedb.org/movie/2');
    expect(imdbLink.target).toBe('_blank');
    expect(gapView.applyImdbRatings).not.toHaveBeenCalled();

    component.externalLinkProvider = 'imdb';
    component.onLinkProviderChange();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.rec-title-link').getAttribute('href')).toBe('/api/tmdb/movie/2/imdb');
    expect(preferencesService.save).toHaveBeenCalledWith({ externalLinkProvider: 'imdb' });
  });

  it('uses the resolved IMDb ID for links after loading ratings', () => {
    recommendationService.getSimilarMovies.and.returnValue(of([{ tmdbId: 2, name: 'Similar title' }] as any));
    gapView.applyImdbRatings.and.callFake(gaps => {
      gaps[0].imdbId = 'tt1234567';
      gaps[0].imdbRating = 7;
      return of(undefined);
    });
    component.externalLinkProvider = 'imdb';
    component.showImdbRatings = true;
    component.selectMovie(seed);
    expect(component.allSimilar[0].externalUrl).toBe('https://www.imdb.com/title/tt1234567/');
  });

  it('shows a retry after a ratings failure and recovers without reloading movies', () => {
    recommendationService.getSimilarMovies.and.returnValue(of([{ tmdbId: 2, name: 'Similar title' }] as any));
    gapView.applyImdbRatings.and.returnValue(throwError(() => new Error('offline')));
    fixture.detectChanges();
    component.showImdbRatings = true;
    component.selectMovie(seed);
    fixture.detectChanges();

    expect(component.imdbRatings.loading).toBeFalse();
    expect(component.imdbRatings.loaded).toBeFalse();
    expect(fixture.nativeElement.textContent).toContain('Could not load IMDb ratings');
    expect(component.filteredSimilar.length).toBe(1);
    gapView.applyImdbRatings.and.returnValue(of(undefined));
    fixture.nativeElement.querySelector('.imdb-status button').click();
    expect(component.imdbRatings.error).toBe('');
    expect(component.imdbRatings.loaded).toBeTrue();
    expect(recommendationService.getSimilarMovies).toHaveBeenCalledTimes(1);
  });

  it('explains empty and partial IMDb results and allows another attempt', () => {
    recommendationService.getSimilarMovies.and.returnValue(of([
      { tmdbId: 2, name: 'One' }, { tmdbId: 3, name: 'Two' },
    ] as any));
    fixture.detectChanges();
    component.showImdbRatings = true;
    component.selectMovie(seed);
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('No IMDb ratings were found.');
    expect(fixture.nativeElement.querySelector('.imdb-status a').getAttribute('href')).toBe('/settings/imdb');

    gapView.applyImdbRatings.and.callFake(gaps => {
      gaps[0].imdbRating = 7;
      return of(undefined);
    });
    fixture.nativeElement.querySelector('.imdb-status button').click();
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('IMDb ratings available for 1 of 2 titles.');
    expect(gapView.applyImdbRatings).toHaveBeenCalledTimes(2);
  });

  it('ignores old ratings requests when selecting another movie', () => {
    recommendationService.getSimilarMovies.and.returnValue(of([{ tmdbId: 2, name: 'Similar title' }] as any));
    const previous = new Subject<void>();
    const current = new Subject<void>();
    gapView.applyImdbRatings.and.returnValues(previous, current);
    component.showImdbRatings = true;
    component.selectMovie(seed);
    component.selectMovie({ ...seed, tmdbId: 999 });
    previous.next();
    expect(component.imdbRatings.loading).toBeTrue();
    expect(component.imdbRatings.loaded).toBeFalse();
    current.next();
    expect(component.imdbRatings.loading).toBeFalse();
  });

  it('allows going back while the similar search is still loading', () => {
    const pending = new Subject<any>();
    recommendationService.getSimilarMovies.and.returnValue(pending);
    fixture.detectChanges();
    component.selectMovie(seed);
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).not.toContain('TMDB did not return any similar movies');
    fixture.nativeElement.querySelector('.result-toolbar button').click();
    pending.next([{ tmdbId: 2, name: 'Old result' }]);
    expect(component.selectedMovie).toBeNull();
    expect(component.allSimilar).toEqual([]);
  });

  it('loads TMDB-backed movies from the default movie library', fakeAsync(() => {
    fixture.detectChanges();
    tick();

    expect(component.selectedLibraries).toEqual(['Movies']);
    expect(libraryService.getMovies).toHaveBeenCalledWith('Movies', 'plex');
    expect(component.movies).toEqual([seed]);
  }));

  it('restores the selected libraries for the active media server', fakeAsync(() => {
    localStorage.setItem(librarySelectionsKey, JSON.stringify({
      'plex:Test Plex': ['4K Movies'],
    }));

    fixture.detectChanges();
    tick();

    expect(component.selectedLibraries).toEqual(['4K Movies']);
    expect(libraryService.getMovies).toHaveBeenCalledWith('4K Movies', 'plex');
  }));

  it('persists library checkbox changes for the active media server', fakeAsync(() => {
    fixture.detectChanges();
    tick();

    component.toggleLibrarySelection('4K Movies');
    tick();

    expect(JSON.parse(localStorage.getItem(librarySelectionsKey) || '{}')).toEqual({
      'plex:Test Plex': ['Movies', '4K Movies'],
    });
  }));

  it('uses the selected movie TMDB ID and marks owned and missing results', fakeAsync(() => {
    recommendationService.getSimilarMovies.and.returnValue(of([
      {
        tmdbId: 1, name: 'Owned', year: '2000', posterUrl: null,
        overview: '', collectionName: 'Similar Movies', owned: true,
      },
      {
        tmdbId: 2, name: 'Missing', year: '2001', posterUrl: null,
        overview: '', collectionName: 'Similar Movies', owned: false,
      },
    ]));
    component.selectedLibraries = ['Movies'];

    component.selectMovie(seed);
    tick();

    expect(recommendationService.getSimilarMovies).toHaveBeenCalledWith(348, ['Movies'], 'plex');
    expect(component.ownedCount).toBe(1);
    expect(component.missingCount).toBe(1);

    component.setView('missing');
    expect(component.filteredSimilar.map(movie => movie.name)).toEqual(['Missing']);
  }));

  it('does not query TMDB when the selected movie has no TMDB ID', () => {
    component.selectMovie({ ...seed, name: 'Unknown', tmdbId: undefined });

    expect(recommendationService.getSimilarMovies).not.toHaveBeenCalled();
    expect(component.errorMessage).toContain('no TMDB ID');
  });

  it('filters misleading sparse ratings by minimum vote count', fakeAsync(() => {
    recommendationService.getSimilarMovies.and.returnValue(of([
      {
        tmdbId: 1, name: 'Two Votes', year: '2024', posterUrl: null,
        overview: '', collectionName: 'Similar Movies', owned: false,
        voteAverage: 7, voteCount: 2,
      },
      {
        tmdbId: 2, name: 'Established', year: '2023', posterUrl: null,
        overview: '', collectionName: 'Similar Movies', owned: false,
        voteAverage: 6.5, voteCount: 189,
      },
    ]));
    component.selectedLibraries = ['Movies'];
    component.minVoteCount = 100;

    component.selectMovie(seed);
    tick();

    expect(component.filteredSimilar.map(movie => movie.name)).toEqual(['Established']);
  }));

  it('uses the chosen rating source independently of badge visibility', () => {
    const lowerTmdbButBetterImdb: Gap = {
      id: 1, name: 'IMDb Winner', year: 2024, posterUrl: null, overview: '',
      groupName: 'Similar Movies', owned: false, externalUrl: '',
      radarrEligible: true, sonarrEligible: false, tmdbRating: 5, tmdbVotes: 500,
    };
    const higherTmdb: Gap = {
      id: 2, name: 'TMDB Winner', year: 2024, posterUrl: null, overview: '',
      groupName: 'Similar Movies', owned: false, externalUrl: '',
      radarrEligible: true, sonarrEligible: false, tmdbRating: 8, tmdbVotes: 500,
    };
    component.allSimilar = [higherTmdb, lowerTmdbButBetterImdb];
    component.ratingSource = 'imdb';
    component.showImdbRatings = false;
    component.sortBy = 'rating';
    gapView.applyImdbRatings.and.callFake(gaps => {
      gaps[0].imdbRating = 4.4;
      gaps[0].imdbVotes = 189;
      gaps[1].imdbRating = 9.1;
      gaps[1].imdbVotes = 1000;
      return of(undefined);
    });

    component.loadImdbRatings();

    expect(component.imdbRatings.loaded).toBeTrue();
    expect(component.filteredSimilar.map(movie => movie.name)).toEqual(['IMDb Winner', 'TMDB Winner']);

    component.showImdbRatings = true;
    component.onRatingPrefsChange();
    expect(component.filteredSimilar.map(movie => movie.name)).toEqual(['IMDb Winner', 'TMDB Winner']);
    component.ratingSource = 'tmdb';
    component.onRatingSourceChange();
    expect(component.filteredSimilar.map(movie => movie.name)).toEqual(['TMDB Winner', 'IMDb Winner']);
    component.minRating = 7;
    component.minVoteCount = 400;
    component.applyFilter();
    expect(component.filteredSimilar.map(movie => movie.name)).toEqual(['TMDB Winner']);
  });

  it('uses the libraries from the movie lookup when sending to Radarr', () => {
    fixture.detectChanges();
    component.selectMovie(seed);
    component.radarrEnabled = true;
    component.selectedLibraries = ['Other'];
    const radarr = TestBed.inject(RadarrService) as jasmine.SpyObj<RadarrService>;
    radarr.addMovie.and.returnValue(of({ message: 'Added' }));
    component.sendToRadarr({ id: 123, name: 'Test', year: 2020, owned: false, radarrEligible: true } as Gap, new Event('click'));
    expect(radarr.addMovie).toHaveBeenCalledWith(123, 'Test', 2020, {
      source: 'plex', server: 'Test Plex', library_names: ['Movies'],
    });
  });

  it('starts with configured quality thresholds when that preference is enabled', fakeAsync(() => {
    preferencesService.load.and.returnValue(of({
      ...DEFAULT_PREFERENCES,
      defaultLibrary: 'Movies',
      qualityFilterEnabled: true,
      minRating: 6,
      minVoteCount: 100,
    }));

    fixture.detectChanges();
    tick();

    expect(component.minRating).toBe(6);
    expect(component.minVoteCount).toBe(100);
  }));
  const tvSeed: Show = { name: 'A series', year: 2020, overview: '', posterUrl: '', tvdbId: 400 };

  it('switches to TV libraries and remembers each media selection independently', () => {
    libraryService.getShows.and.returnValue(of({ shows: [tvSeed] }));
    fixture.detectChanges();
    component.toggleLibrarySelection('4K Movies');
    const movieSelection = [...component.selectedLibraries];
    const tvButton = Array.from(fixture.nativeElement.querySelectorAll('button') as NodeListOf<HTMLButtonElement>)
      .find(button => button.textContent.trim() === 'TV Shows');
    tvButton.click();
    fixture.detectChanges();
    expect(component.mediaType).toBe('tv');
    expect(component.libraries.map(lib => lib.title)).toEqual(['TV', 'TV 4K']);
    expect(component.movies).toEqual([tvSeed]);
    expect(fixture.nativeElement.textContent).toContain('Choose a TV show you liked');
    component.toggleLibrarySelection('TV 4K');
    component.setMediaType('movie');
    expect(component.selectedLibraries).toEqual(movieSelection);
    component.setMediaType('tv');
    expect(component.selectedLibraries).toEqual(['TV', 'TV 4K']);
  });

  it('accepts TVDB-only seeds and maps TV ratings, links, and Sonarr eligibility', () => {
    recommendationService.getSimilarShows.and.returnValue(of([
      { tmdbId: 10, tvdbId: 20, imdbId: 'tt100', name: 'Mapped', year: '2020', voteAverage: 8, voteCount: 50 },
      { tmdbId: 11, name: 'Unmapped', year: '2010', voteAverage: 7, voteCount: 10 },
    ] as any));
    fixture.detectChanges();
    component.setMediaType('tv');
    component.showImdbRatings = true;
    component.selectMovie(tvSeed);
    expect(recommendationService.getSimilarShows).toHaveBeenCalledWith(tvSeed, ['TV'], 'plex');
    expect(recommendationService.getSimilarMovies).not.toHaveBeenCalled();
    expect(component.allSimilar[0]).toEqual(jasmine.objectContaining({
      tmdbId: 10, tvdbId: 20, imdbId: 'tt100', sonarrEligible: true, radarrEligible: false,
      tmdbRating: 8, tmdbVotes: 50, externalUrl: 'https://www.imdb.com/title/tt100/',
    }));
    expect(component.allSimilar[1].sonarrEligible).toBeFalse();
    expect(gapView.applyImdbRatings).toHaveBeenCalledWith(component.allSimilar, { suppressErrors: false, mediaType: 'tv' });
    component.sortBy = 'year';
    component.sortDirection = 'asc';
    component.applyFilter();
    expect(component.filteredSimilar.map(g => g.tmdbId)).toEqual([11, 10]);
    component.externalLinkProvider = 'imdb';
    component.onLinkProviderChange();
    expect(component.allSimilar[0].externalUrl).toBe('https://www.imdb.com/title/tt100/');
    expect(component.allSimilar[1].externalUrl).toContain('/tmdb/tv/11/imdb');
  });

  it('hides TMDB controls in TV mode and uses IMDb without overwriting movie preferences', async () => {
    recommendationService.getSimilarShows.and.returnValue(of([
      { tmdbId: 10, imdbId: 'tt100', name: 'Show A', year: '2020', voteAverage: 9, voteCount: 100 },
      { tmdbId: 11, imdbId: 'tt101', name: 'Show B', year: '2020', voteAverage: 4, voteCount: 200 },
    ] as any));
    gapView.applyImdbRatings.and.callFake(gaps => {
      gaps[0].imdbRating = 3;
      gaps[1].imdbRating = 8;
      return of(undefined);
    });
    fixture.detectChanges();
    component.ratingSource = 'tmdb';
    component.externalLinkProvider = 'tmdb';
    component.setMediaType('tv');
    component.selectMovie(tvSeed);
    component.sortBy = 'rating';
    component.minRating = 6;
    component.applyFilter();
    fixture.detectChanges();
    await fixture.whenStable();
    expect(component.filteredSimilar.map(g => g.tmdbId)).toEqual([11]);
    expect(fixture.nativeElement.textContent).not.toContain('TMDB');
    expect(fixture.nativeElement.querySelector('.rating-chip.tmdb')).toBeNull();
    expect(fixture.nativeElement.querySelector('#similarShowTmdb')).toBeNull();
    expect(fixture.nativeElement.querySelector('#similarRatingSource').value).toBe('imdb');
    expect(fixture.nativeElement.querySelector('#similarLinkProvider').value).toBe('imdb');
    expect(component.ratingSource).toBe('tmdb');
    expect(component.externalLinkProvider).toBe('tmdb');
    component.setMediaType('movie');
    expect(component.effectiveRatingSource).toBe('tmdb');
    expect(component.effectiveLinkProvider).toBe('tmdb');
  });

  it('sends TVDB IDs to Sonarr with the selected libraries for automatic routing, and blocks duplicates', () => {
    sonarrService.getConfig.and.returnValue(of({ enabled: true } as any));
    recommendationService.getSimilarShows.and.returnValue(of([
      { tmdbId: 10, tvdbId: 20, name: 'Mapped', year: '2020' },
      { tmdbId: 11, name: 'Unmapped', year: '2020' },
    ] as any));
    fixture.detectChanges();
    component.setMediaType('tv');
    component.selectMovie(tvSeed);
    fixture.detectChanges();
    const buttons = fixture.nativeElement.querySelectorAll('.rec-card button');
    expect(buttons[1].disabled).toBeTrue();
    expect(buttons[1].textContent).toContain('No TVDB match');
    buttons[0].click();
    expect(sonarrService.addSeries).toHaveBeenCalledOnceWith(20, 'Mapped', {
      source: 'plex', server: 'Test Plex', library_names: ['TV'],
    });
    expect(component.sonarrLabel(component.allSimilar[0])).toBe('In Sonarr');
    component.sendToSonarr(component.allSimilar[0], new Event('click'));
    component.sendToSonarr(component.allSimilar[1], new Event('click'));
    expect(sonarrService.addSeries).toHaveBeenCalledTimes(1);
    expect(component.radarrStatus(20)).toBeUndefined();
    component.setMediaType('movie');
    expect(component.selectedMovie).toBeNull();
  });

  it('cancels stale recommendations and ratings when switching media', () => {
    const pending = new Subject<any[]>();
    recommendationService.getSimilarShows.and.returnValue(pending);
    fixture.detectChanges();
    component.setMediaType('tv');
    component.selectMovie(tvSeed);
    expect(pending.observed).toBeTrue();
    component.setMediaType('movie');
    expect(pending.observed).toBeFalse();
    pending.next([{ tmdbId: 10, name: 'Stale show' }]);
    expect(component.allSimilar).toEqual([]);
    expect(component.loadingSimilar).toBeFalse();

    const ratings = new Subject<void>();
    gapView.applyImdbRatings.and.returnValue(ratings);
    recommendationService.getSimilarShows.and.returnValue(of([{ tmdbId: 10, name: 'Show' }] as any));
    component.setMediaType('tv');
    component.showImdbRatings = true;
    component.selectMovie(tvSeed);
    expect(ratings.observed).toBeTrue();
    component.setMediaType('movie');
    expect(ratings.observed).toBeFalse();
    expect(component.imdbRatings.loading).toBeFalse();
  });

  it('cancels pending library loads and handles a server without TV libraries', () => {
    const pending = new Subject<{ shows: Show[] }>();
    libraryService.getShows.and.returnValue(pending);
    fixture.detectChanges();
    component.setMediaType('tv');
    expect(pending.observed).toBeTrue();
    component.setMediaType('movie');
    expect(pending.observed).toBeFalse();
    expect(component.movies).toEqual([seed]);
    (component as any).allLibraries = [{ title: 'Movies', type: 'movie' }];
    component.setMediaType('tv');
    fixture.detectChanges();
    expect(component.selectedLibraries).toEqual([]);
    expect(component.movies).toEqual([]);
    expect(component.loadingMovies).toBeFalse();
    expect(fixture.nativeElement.textContent).toContain('No TV libraries found');
  });

});
