import { DiscoveryHeaderComponent } from '../discovery-header/discovery-header.component';
import { MissingTabsComponent } from '../missing-tabs/missing-tabs.component';
import { CardLoaderComponent } from '../result-pagination/card-loader.component';
import { ScanActionComponent, ScanPanelComponent } from '../scan-panel/scan-panel.component';
import { ResultPaginationComponent } from '../result-pagination/result-pagination.component';
import { ComponentFixture, TestBed, fakeAsync, tick } from '@angular/core/testing';
import { HttpClientTestingModule } from '@angular/common/http/testing';
import { By } from '@angular/platform-browser';
import { RouterTestingModule } from '@angular/router/testing';
import { NavigationEnd, Router } from '@angular/router';
import { FormsModule } from '@angular/forms';
import { Component, Input, Output, EventEmitter } from '@angular/core';
import { defer, of, Subject, throwError } from 'rxjs';
import { RecommendedComponent } from './recommended.component';
import { ActiveServerService, ActiveServer, MediaServerSource } from '../../services/active-server.service';
import { MediaLibrary } from '../../models/media-server.model';
import { LibraryService } from '../../services/library.service';
import { RecommendationService } from '../../services/recommendation.service';
import { TvdbService } from '../../services/tvdb.service';
import { PreferencesService, DEFAULT_PREFERENCES } from '../../services/preferences.service';
import { ExportService } from '../../services/export.service';
import { RadarrService } from '../../services/radarr.service';
import { SonarrService } from '../../services/sonarr.service';
import { ImdbService } from '../../services/imdb.service';
import { TmdbService } from '../../services/tmdb/tmdb.service';
import { Gap } from '../../models/recommendation.model';
import { CompactNumberPipe } from '../../pipes/compact-number.pipe';
import { TranslatePipe } from '../../pipes/translate.pipe';
import { I18nService } from '../../services/i18n.service';

@Component({ selector: 'app-confirm-modal', template: '', standalone: false })
class MockConfirmModalComponent {
  @Input() visible = false;
  @Input() title = '';
  @Input() message = '';
  @Input() confirmText = '';
  @Input() cancelText = '';
  @Input() type = 'warning';
  @Output() confirmed = new EventEmitter<void>();
  @Output() cancelled = new EventEmitter<void>();
}

function gap(p: Partial<Gap>): Gap {
  return {
    id: 0, name: '', year: '', posterUrl: null, overview: '',
    groupName: '', owned: false, externalUrl: '', radarrEligible: false, sonarrEligible: false, ...p,
  };
}

function activeServer(source: MediaServerSource, server: string, libraries: MediaLibrary[]): ActiveServer {
  const typeLabel = ({ plex: 'Plex', jellyfin: 'Jellyfin', emby: 'Emby' } as const)[source];
  return { source, typeLabel, server, libraries, response: { server, libraries } };
}

describe('RecommendedComponent', () => {
  const resultViewKey = 'gaps-missing-movies-result-view';
  const tvResultViewKey = 'gaps-missing-tv-result-view';
  let component: RecommendedComponent;
  let fixture: ComponentFixture<RecommendedComponent>;

  let activeServerService: jasmine.SpyObj<ActiveServerService>;
  let libraryService: jasmine.SpyObj<LibraryService>;
  let recommendationService: jasmine.SpyObj<RecommendationService>;
  let tvdbService: jasmine.SpyObj<TvdbService>;
  let preferencesService: jasmine.SpyObj<PreferencesService>;
  let exportService: jasmine.SpyObj<ExportService>;
  let radarrService: jasmine.SpyObj<RadarrService>;
  let sonarrService: jasmine.SpyObj<SonarrService>;
  let imdbService: jasmine.SpyObj<ImdbService>;
  let tmdbService: jasmine.SpyObj<TmdbService>;

  beforeEach(async () => {
    localStorage.removeItem(resultViewKey);
    localStorage.removeItem(tvResultViewKey);
    activeServerService = jasmine.createSpyObj('ActiveServerService', ['getActive']);
    libraryService = jasmine.createSpyObj('LibraryService', ['getMovies', 'getShows']);
    recommendationService = jasmine.createSpyObj('RecommendationService', [
      'getGapsForMovie', 'moviePage', 'movieAction', 'startScan', 'getScanProgress', 'cancelScan', 'getIgnored',
      'addIgnored', 'removeIgnored', 'addIgnoredBulk', 'removeIgnoredBulk',
    ]);
    tvdbService = jasmine.createSpyObj('TvdbService', [
      'getConfig', 'getShowGaps', 'startScan', 'getScanProgress', 'cancelScan', 'getIgnored',
      'addIgnored', 'removeIgnored', 'addIgnoredBulk', 'removeIgnoredBulk',
    ]);
    preferencesService = jasmine.createSpyObj('PreferencesService', ['load', 'save']);
    exportService = jasmine.createSpyObj('ExportService', ['exportGaps']);
    exportService.exportGaps.and.returnValue(Promise.resolve());
    radarrService = jasmine.createSpyObj('RadarrService', ['getConfig', 'getLibraryTmdbIds', 'addMovie']);
    sonarrService = jasmine.createSpyObj('SonarrService', ['getConfig', 'getLibraryTvdbIds', 'addSeries']);
    imdbService = jasmine.createSpyObj('ImdbService', ['getConfig', 'getRatings']);

    activeServerService.getActive.and.returnValue(of(null));
    recommendationService.getIgnored.and.returnValue(of([]));
    recommendationService.getScanProgress.and.returnValue(of({
      status: 'idle', processed: 0, total: 0, current_movie: '', collections_found: 0,
      gaps: [], total_owned: 0, libraries: [], completed_at: null, error: null,
    }));
    tvdbService.getConfig.and.returnValue(of({ enabled: false, api_key: '', pin: '', language: 'eng' }));
    tvdbService.getIgnored.and.returnValue(of([]));
    tvdbService.getScanProgress.and.returnValue(of({
      status: 'idle', phase: 'shows', processed: 0, total: 0, current_show: '', franchises_found: 0,
      gaps: [], total_owned: 0, libraries: [], completed_at: null, error: null,
    }));
    radarrService.getConfig.and.returnValue(of(null as any));
    sonarrService.getConfig.and.returnValue(of(null as any));
    preferencesService.save.and.returnValue(of({} as any));
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES }));
    imdbService.getConfig.and.returnValue(of({ datasetUrl: '' }));
    imdbService.getRatings.and.returnValue(of({ ratings: {} }));
    tmdbService = jasmine.createSpyObj('TmdbService', ['getGenres']);
    tmdbService.getGenres.and.returnValue(of([]));

    await TestBed.configureTestingModule({
      imports: [DiscoveryHeaderComponent, MissingTabsComponent, ResultPaginationComponent, CardLoaderComponent, ScanActionComponent, ScanPanelComponent,
        HttpClientTestingModule, FormsModule, RouterTestingModule, TranslatePipe],
      declarations: [RecommendedComponent, MockConfirmModalComponent, CompactNumberPipe],
      providers: [
        { provide: ActiveServerService, useValue: activeServerService },
        { provide: LibraryService, useValue: libraryService },
        { provide: RecommendationService, useValue: recommendationService },
        { provide: TvdbService, useValue: tvdbService },
        { provide: PreferencesService, useValue: preferencesService },
        { provide: ExportService, useValue: exportService },
        { provide: RadarrService, useValue: radarrService },
        { provide: SonarrService, useValue: sonarrService },
        { provide: ImdbService, useValue: imdbService },
        { provide: TmdbService, useValue: tmdbService },
      ],
    }).compileComponents();

    fixture = TestBed.createComponent(RecommendedComponent);
    component = fixture.componentInstance;
  });

  afterEach(() => {
    localStorage.removeItem(resultViewKey);
    localStorage.removeItem(tvResultViewKey);
  });

  it('should create', () => {
    expect(component).toBeTruthy();
  });

  it('defers downloader inventory until the current results can be sent to it', () => {
    radarrService.getConfig.and.returnValue(of({ enabled: true } as any));
    radarrService.getLibraryTmdbIds.and.returnValue(of({ tmdb_ids: [42] }));
    fixture.detectChanges();
    expect(radarrService.getLibraryTmdbIds).not.toHaveBeenCalled();
    expect(sonarrService.getConfig).not.toHaveBeenCalled();

    component.allGaps = [gap({ id: 42, name: 'Missing', radarrEligible: true })];
    component.applyFilter();
    component.applyFilter();

    expect(radarrService.getLibraryTmdbIds).toHaveBeenCalledTimes(1);
    expect(component.downloaderStatusOf(42)).toBe('sent');
    expect(sonarrService.getConfig).not.toHaveBeenCalled();
  });

  it('loads the chosen IMDb source, pairs its votes and rating, and preserves unknown/owned titles', () => {
    fixture.detectChanges();
    component.allGaps = [
      gap({ id: 1, year: 2000, groupName: 'A', tmdbRating: 9, tmdbVotes: 1000 }),
      gap({ id: 2, year: 2000, groupName: 'B', tmdbRating: 4, tmdbVotes: 1 }),
      gap({ id: 3, year: 2000, groupName: 'Unknown' }),
      gap({ id: 4, year: 2000, groupName: 'Owned', owned: true }),
    ];
    imdbService.getRatings.and.returnValue(of({ ratings: {
      '1': { imdbId: 'tt1', aggregateRating: 9, voteCount: 10 },
      '2': { imdbId: 'tt2', aggregateRating: 8, voteCount: 500 },
      '4': { imdbId: 'tt4', aggregateRating: 2, voteCount: 1 },
    } }));
    component.ratingSource = 'imdb';
    component.showImdbRatings = false;
    component.minRating = 6;
    component.minVoteCount = 100;
    component.sortBy = 'rating';
    component.onRatingSourceChange();
    expect(imdbService.getRatings).toHaveBeenCalledTimes(1);
    expect(component.filteredGroups.flatMap(g => g.gaps.map(g => g.id))).toEqual([2, 4, 3]);
    expect(component.ratingHiddenCount).toBe(1);
    expect(preferencesService.save).toHaveBeenCalledWith({ ratingSource: 'imdb' });
    component.showImdbRatings = true;
    component.onRatingPrefsChange();
    expect(component.filteredGroups[0].gaps[0].id).toBe(2);
    expect(imdbService.getRatings).toHaveBeenCalledTimes(1);
    component.ratingSource = 'tmdb';
    component.onRatingSourceChange();
    expect(component.filteredGroups[0].gaps[0].id).toBe(1);
  });

  it('loads IMDb badges independently of TMDB filtering and sorting without duplicate requests', () => {
    fixture.detectChanges();
    component.ratingSource = 'tmdb';
    component.showImdbRatings = false;
    component.sortBy = 'rating';
    component.minRating = 6;
    component.allGaps = [
      gap({ id: 1, year: 2000, groupName: 'A', tmdbRating: 9 }),
      gap({ id: 2, year: 2000, groupName: 'B', tmdbRating: 7 }),
      gap({ id: 3, year: 2000, groupName: 'C', tmdbRating: 4 }),
    ];
    component.applyFilter();
    expect(imdbService.getRatings).not.toHaveBeenCalled();

    const pending = new Subject<any>();
    imdbService.getRatings.and.returnValue(pending);
    component.showImdbRatings = true;
    component.onRatingPrefsChange();
    expect(component.imdbRatings.loading).toBeTrue();
    expect(imdbService.getRatings).toHaveBeenCalledOnceWith([1, 2, 3]);
    component.applyFilter();
    expect(imdbService.getRatings).toHaveBeenCalledTimes(1);

    pending.next({ ratings: {
      '1': { imdbId: 'tt1', aggregateRating: 2, voteCount: 100 },
      '2': { imdbId: 'tt2', aggregateRating: 8, voteCount: 200 },
      '3': { imdbId: 'tt3', aggregateRating: 10, voteCount: 300 },
    } });
    pending.complete();
    expect(component.allGaps[0].imdbRating).toBe(2);
    expect(component.imdbRatings.ratingCount).toBe(3);
    expect(component.ratingSource).toBe('tmdb');
    expect(component.filteredGroups.flatMap(g => g.gaps.map(g => g.id))).toEqual([1, 2]);
    component.showImdbRatings = false;
    component.onRatingPrefsChange();
    component.showImdbRatings = true;
    component.onRatingPrefsChange();
    expect(imdbService.getRatings).toHaveBeenCalledTimes(1);
  });

  it('loads IMDb for new results when badges were already enabled with TMDB selected', () => {
    component.ratingSource = 'tmdb';
    component.showImdbRatings = true;
    component.allGaps = [gap({ id: 1, year: 2000 })];
    component.applyFilter();
    expect(imdbService.getRatings).toHaveBeenCalledOnceWith([1]);
    component.allGaps = [gap({ id: 2, year: 2000 })];
    component.applyFilter();
    expect(imdbService.getRatings).toHaveBeenCalledTimes(2);
    expect(imdbService.getRatings.calls.mostRecent().args).toEqual([[2]]);
  });

  for (const source of ['imdb', 'tmdb'] as const) {
    it(`shows IMDb failures and retries while keeping the ${source} source selected`, () => {
      component.showImdbRatings = source === 'tmdb';
      component.ratingSource = source;
      component.allGaps = [gap({ id: 1, year: 2000 })];
      imdbService.getRatings.and.returnValue(throwError(() => new Error('offline')));
      component.applyFilter();
      expect(component.imdbRatings.error).toContain('Could not load');
      component.applyFilter();
      expect(imdbService.getRatings).toHaveBeenCalledTimes(1);
      imdbService.getRatings.and.returnValue(of({ ratings: {} }));
      component.loadImdbRatings(true);
      expect(component.imdbRatings.loaded).toBeTrue();
      expect(component.ratingSource).toBe(source);
    });
  }

  it('cancels a pending IMDb source load when the results are cleared', () => {
    const pending = new Subject<any>();
    imdbService.getRatings.and.returnValue(pending);
    component.ratingSource = 'imdb';
    component.allGaps = [gap({ id: 1, year: 2000 })];
    component.applyFilter();
    expect(component.imdbRatings.loading).toBeTrue();
    component.clearResults();
    pending.next({ ratings: { '1': { aggregateRating: 9, voteCount: 200 } } });
    expect(component.imdbRatings.loading).toBeFalse();
    expect(component.imdbRatings.loaded).toBeFalse();
    expect(component.filteredGroups).toEqual([]);
  });

  it('migrates a saved popularity sort to vote count using the selected rating source', () => {
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES, ratingSource: 'imdb', missingFilters: {
      view: 'all', sortBy: 'popularity', genreFilter: null, showFuture: true,
    } }));
    fixture.detectChanges();
    expect(component.sortBy).toBe('votes');
    component.allGaps = [
      gap({ id: 1, groupName: 'A', imdbVotes: 10, tmdbVotes: 500 }),
      gap({ id: 2, groupName: 'B', imdbVotes: 200, tmdbVotes: 5 }),
    ];
    component.onResultFilterChange();
    expect(component.filteredGroups.map(g => g.name)).toEqual(['B', 'A']);
    expect(preferencesService.save).toHaveBeenCalledWith({ missingFilters: jasmine.objectContaining({ sortBy: 'votes' }) });
  });

  it('restores ascending sorting and orders collections by their first visible title', () => {
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES, missingFilters: {
      view: 'all', sortBy: 'year', sortDirection: 'asc', genreFilter: null, showFuture: true,
    } }));
    fixture.detectChanges();
    component.allGaps = [
      gap({ id: 1, groupName: 'A', year: 2000, tmdbRating: 8 }),
      gap({ id: 2, groupName: 'A', year: 1980, tmdbRating: 2 }),
      gap({ id: 3, groupName: 'A', year: 2010, tmdbRating: 8 }),
      gap({ id: 4, groupName: 'B', year: 1990, tmdbRating: 8 }),
    ];
    component.minRating = 6;
    component.applyFilter();
    expect(component.sortDirection).toBe('asc');
    expect(component.filteredGroups.map(g => g.name)).toEqual(['B', 'A']);
    expect(component.filteredGroups[1].gaps.map(g => g.year)).toEqual([2000, 2010]);
    component.sortDirection = 'desc';
    component.onResultFilterChange();
    expect(component.filteredGroups.map(g => g.name)).toEqual(['A', 'B']);
    expect(component.filteredGroups[0].gaps.map(g => g.year)).toEqual([2010, 2000]);
    expect(preferencesService.save).toHaveBeenCalledWith({ missingFilters: jasmine.objectContaining({ sortDirection: 'desc' }) });
  });

  it('applies and remembers changes made through the shared results toolbar', async () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.allGaps = [
      gap({ id: 1, name: 'Older', year: 2000, groupName: 'A' }),
      gap({ id: 2, name: 'Newer', year: 2020, groupName: 'B' }),
    ];
    component.applyFilter();
    fixture.detectChanges();
    await fixture.whenStable();
    const toolbar: HTMLElement = fixture.nativeElement.querySelector('app-discovery-header:not([section="intro"])');
    const sort = toolbar.querySelector<HTMLSelectElement>('.result-sort')!;
    const sortLabel = toolbar.querySelector<HTMLLabelElement>('label[for="' + sort.id + '"]')!;
    expect(sortLabel.textContent?.trim()).toBe('Sort by');
    expect(sortLabel.control).toBe(sort);
    expect(Array.from(sort.options).filter(option => !option.disabled).map(option => option.text)).toContain('Title');
    expect(Array.from(sort.options).filter(option => !option.disabled).map(option => option.text)).toContain('Year');
    sort.value = 'year';
    sort.dispatchEvent(new Event('change'));
    expect(component.sortBy).toBe('year');
    expect(component.filteredGroups[0].name).toBe('B');
    expect(preferencesService.save).toHaveBeenCalledWith({ missingFilters: jasmine.objectContaining({ sortBy: 'year' }) });
    fixture.detectChanges();
    await fixture.whenStable();
    toolbar.querySelector<HTMLButtonElement>('button.result-direction')!.click();
    expect(component.filteredGroups[0].name).toBe('A');
    expect(preferencesService.save).toHaveBeenCalledWith({ missingFilters: jasmine.objectContaining({ sortDirection: 'asc' }) });
    const search = toolbar.querySelector<HTMLInputElement>('.result-controls input')!;
    search.value = 'Older';
    search.dispatchEvent(new Event('input'));
    expect(component.filteredGroups.map(g => g.name)).toEqual(['A']);
    expect(toolbar.querySelector('#recShowFuture')).toBeNull();
  });

  it('sorts stacks by their filtered missing count and reverses the order with the arrow', async () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.ignoredIds = new Set([2]);
    component.resultLibrary = 'Movies';
    component.sortDirection = 'asc';
    component.allGaps = [
      gap({ id: 1, name: 'Missing A', groupName: 'A', libraries: ['Movies'] }),
      gap({ id: 2, name: 'Ignored A', groupName: 'A', libraries: ['Movies'] }),
      gap({ id: 3, name: 'Owned A', groupName: 'A', owned: true, libraries: ['Movies'] }),
      gap({ id: 4, name: 'Missing B', groupName: 'B', libraries: ['Movies'] }),
      gap({ id: 5, name: 'Another missing B', groupName: 'B', libraries: ['Movies'] }),
      gap({ id: 6, name: 'Archived A', groupName: 'A', libraries: ['Archive'] }),
    ];
    component.applyFilter();
    fixture.detectChanges();
    await fixture.whenStable();

    const page: HTMLElement = fixture.nativeElement;
    const sort = page.querySelector<HTMLSelectElement>('.result-sort')!;
    sort.value = 'missingCount';
    sort.dispatchEvent(new Event('change'));
    fixture.detectChanges();
    expect(component.filteredGroups.map(group => group.name)).toEqual(['B', 'A']);
    expect(page.querySelector('.result-stack-footer')?.textContent).toContain('2 missing');
    expect(preferencesService.save).toHaveBeenCalledWith({ missingFilters: jasmine.objectContaining({ sortBy: 'missingCount' }) });

    page.querySelector<HTMLButtonElement>('button.result-direction')!.click();
    fixture.detectChanges();
    expect(component.filteredGroups.map(group => group.name)).toEqual(['A', 'B']);
    expect(page.querySelector('.result-stack-footer')?.textContent).toContain('1 missing');
    expect(preferencesService.save).toHaveBeenCalledWith({
      missingFilters: jasmine.objectContaining({ sortBy: 'missingCount', sortDirection: 'asc' }),
    });

    component.searchFilter = 'Another missing B';
    component.applyFilter();
    fixture.detectChanges();
    expect(component.filteredGroups.map(group => group.name)).toEqual(['B']);
    expect(page.querySelector('.result-stack-footer')?.textContent).toContain('1 missing');
  });

  it('hides TMDB throughout Missing TV results even when movie preferences enable it', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.mediaType = 'tv';
    component.tvdbEnabled = true;
    component.ratingSource = 'tmdb';
    component.showTmdbRatings = true;
    component.allGaps = [gap({ id: 1, name: 'Show', year: 2020, groupName: 'Franchise', tmdbRating: 8 })];
    component.applyFilter();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('app-discovery-header:not([section="intro"])')).not.toBeNull();
    expect(fixture.nativeElement.querySelector('#recShowFuture')).toBeNull();
    expect(fixture.nativeElement.textContent).not.toContain('TMDB');
    expect(fixture.nativeElement.querySelector('.rating-chip.tmdb')).toBeNull();
  });

  it('offers a first scan, then a quick update after a completed scan with no gaps', fakeAsync(() => {
    activeServerService.getActive.and.returnValue(of(activeServer('plex', 'Plex', [
      { title: 'Movies', type: 'movie' }, { title: 'Other Movies', type: 'movie' },
    ])));
    libraryService.getMovies.and.returnValue(of({ movies: [{ name: 'Alien', year: 1979, posterUrl: null, overview: '' }] }));
    fixture.detectChanges();
    component.toggleLibrarySelection('Movies');
    fixture.detectChanges();
    const primary = () => fixture.nativeElement.querySelector('.scan-action button') as HTMLButtonElement;
    expect(primary().textContent).toContain('Scan for Gaps');
    expect(fixture.nativeElement.textContent).toContain('Your Movies');
    expect(fixture.nativeElement.textContent).not.toContain('Full Rescan');

    recommendationService.startScan.and.returnValue(of({ status: 'started', total: 1, mode: 'full' }));
    recommendationService.getScanProgress.and.returnValue(of({
      status: 'done', processed: 1, total: 1, current_movie: '', collections_found: 0,
      gaps: [], total_owned: 1, libraries: ['Movies'], completed_at: '2026-09-24T12:00:00Z', error: null,
    }));
    primary().click();
    tick();
    fixture.detectChanges();
    expect(recommendationService.startScan).toHaveBeenCalledWith(['Movies'], true, false, 'plex', false);
    expect(primary().textContent).toContain('Check for New Gaps');
    expect(component.lastCheckedAt).toBe('2026-09-24T12:00:00Z');

    primary().click();
    tick();
    expect(recommendationService.startScan).toHaveBeenCalledWith(['Movies'], true, false, 'plex', true);
    component.clearResults();
    component.showScanResults();
    expect(component.scanMode).toBeTrue();
    expect(component.allGaps).toEqual([]);
    component.toggleLibrarySelection('Other Movies');
    fixture.detectChanges();
    expect(primary().textContent).toContain('Scan for Gaps');
    expect(component.lastCheckedAt).toBe('2026-09-24T12:00:00Z');
    expect(component.lastCheckedLibraries).toEqual(['Movies']);
    fixture.destroy();
  }));

  it('restores an empty completed scan and its quick-update action on page load', () => {
    activeServerService.getActive.and.returnValue(of(activeServer('plex', 'Plex', [{ title: 'Movies', type: 'movie' }])));
    libraryService.getMovies.and.returnValue(of({ movies: [] }));
    recommendationService.getScanProgress.and.returnValue(of({
      status: 'done', processed: 1, total: 1, current_movie: '', collections_found: 0,
      gaps: [], total_owned: 1, libraries: ['Movies'], completed_at: '2026-09-24T12:00:00Z', error: null,
    }));
    fixture.detectChanges();
    expect(component.scanMode).toBeTrue();
    expect(component.canQuickUpdate).toBeTrue();
    expect(fixture.nativeElement.textContent).toContain('Last checked');
    expect(fixture.nativeElement.textContent).toContain('Scan options');
    expect(fixture.nativeElement.textContent).toContain('No gaps found');

    TestBed.inject(I18nService).use('fr');
    fixture.detectChanges();
    const text = fixture.nativeElement.textContent;
    expect(text).toContain('Options d’analyse');
    expect(text).toContain('Dernière vérification');
    expect(text).toContain('sept.');
    expect(text).not.toContain('Last checked');
    expect(text).not.toContain('Scan options');
  });

  it('keeps the next scan selection separate from displayed results across Movies and TV Shows', () => {
    const serverName = 'Separate scan selections';
    const draftKey = 'gaps2.scan-libraries.' + JSON.stringify(['movie', 'plex', serverName]);
    localStorage.removeItem(draftKey);
    try {
      activeServerService.getActive.and.returnValue(of(activeServer('plex', serverName, [
        { title: 'Movies', type: 'movie' }, { title: 'Archive', type: 'movie' },
        { title: 'TV', type: 'show' }, { title: 'TV Archive', type: 'show' },
      ])));
      recommendationService.getScanProgress.and.returnValue(of({
        status: 'done', processed: 1, total: 1, current_movie: '', collections_found: 1,
        gaps: [{ tmdbId: 1, name: 'Movie result', year: '2020', collectionName: 'Movies', libraries: ['Movies'] }] as any,
        total_owned: 1, libraries: ['Movies'], completed_at: '2026-09-24T12:00:00Z', error: null,
      }));
      tvdbService.getScanProgress.and.returnValue(of({
        status: 'done', phase: 'titles', processed: 1, total: 1, current_show: '', franchises_found: 1,
        gaps: [{ tvdbId: 2, name: 'TV result', year: '2020', franchiseName: 'TV', libraries: ['TV Archive'] }] as any,
        total_owned: 1, libraries: ['TV Archive'], completed_at: '2026-09-24T13:00:00Z', error: null,
      }));
      fixture.detectChanges();

      expect(component.selectedLibraries).toEqual(['Movies']);
      component.toggleLibrarySelection('Movies');
      component.toggleLibrarySelection('Archive');
      expect(component.selectedLibraries).toEqual(['Archive']);
      expect(component.allGaps.map(result => result.name)).toEqual(['Movie result']);
      expect(component.lastCheckedLibraries).toEqual(['Movies']);
      expect(component.resultLibraries).toEqual(['Movies']);
      expect(component.canQuickUpdate).toBeFalse();

      component.setMediaType('tv');
      expect(component.selectedLibraries).toEqual(['TV Archive']);
      expect(component.allGaps.map(result => result.name)).toEqual(['TV result']);
      expect(tvdbService.getScanProgress).toHaveBeenCalledWith('tvdb', true);

      component.setMediaType('movie');
      expect(component.selectedLibraries).toEqual(['Archive']);
      expect(component.allGaps.map(result => result.name)).toEqual(['Movie result']);
      expect(libraryService.getMovies).not.toHaveBeenCalled();
      expect(recommendationService.startScan).not.toHaveBeenCalled();
      expect(tvdbService.startScan).not.toHaveBeenCalled();
    } finally {
      localStorage.removeItem(draftKey);
    }
  });

  it('keeps TV scans full and disables the primary action while busy or unselected', () => {
    const scan = spyOn(component, 'scanLibrary');
    const update = spyOn(component, 'updateScan');
    component.runPrimaryScan();
    expect(scan).not.toHaveBeenCalled();
    component.mediaType = 'tv';
    component.selectedLibraries = ['TV'];
    (component as any).cacheCompletedScan(['TV'], [], 1);
    component.runPrimaryScan();
    expect(scan).toHaveBeenCalledTimes(1);
    expect(update).not.toHaveBeenCalled();
    component.loadingGaps = true;
    component.runPrimaryScan();
    component.toggleLibrarySelection('Other TV');
    expect(scan).toHaveBeenCalledTimes(1);
    expect(component.selectedLibraries).toEqual(['TV']);
  });

  it('isolates completed TV scans by metadata provider', () => {
    component.mediaType = 'tv';
    component.tvProvider = 'tvdb';
    const tvdbKey = (component as any).scanKey(['TV']);
    component.tvProvider = 'tmdb';
    const tmdbKey = (component as any).scanKey(['TV']);

    expect(tmdbKey).not.toBe(tvdbKey);

    component.mediaType = 'movie';
    const movieKey = (component as any).scanKey(['Movies']);
    expect(movieKey).toBe(JSON.stringify(['plex', '', 'movie', ['Movies']]));
  });

  it('loads the library when leaving results opened from a dashboard link', () => {
    dashboardLink('movie');
    recommendationService.getScanProgress.and.returnValue(of({
      status: 'done', processed: 1, total: 1, current_movie: '', collections_found: 0,
      gaps: [], total_owned: 1, libraries: ['Movies'], completed_at: '2026-09-24T12:00:00Z', error: null,
    }));
    libraryService.getMovies.and.returnValue(of({ movies: [{ name: 'Alien', year: 1979, posterUrl: null, overview: '' }] }));
    fixture.detectChanges();
    component.browseLibrary();
    expect(component.scanMode).toBeFalse();
    expect(component.items[0].name).toBe('Alien');
    expect(component.canQuickUpdate).toBeTrue();
    component.showScanResults();
    expect(component.scanMode).toBeTrue();
    expect(recommendationService.startScan).not.toHaveBeenCalled();
  });

  it('restores the configured TV provider when leaving historical results', () => {
    component.mediaType = 'tv';
    component.tvProvider = 'tvdb';
    (component as any).configuredTvProvider = 'tmdb';
    (component as any).viewingSavedScan = true;

    component.browseLibrary();

    expect(component.tvProvider).toBe('tmdb');
    expect(tvdbService.getIgnored).toHaveBeenCalledWith('tmdb');
  });

  it('should detect Plex as active source and load movie libraries', fakeAsync(() => {
    activeServerService.getActive.and.returnValue(of(activeServer('plex', 'My Plex',
      [{ title: 'Movies', type: 'movie' }, { title: 'TV', type: 'show' }])));
    fixture.detectChanges();
    tick();

    expect(component.hasServer).toBeTrue();
    expect(component.activeSource).toBe('plex');
    expect(component.activeServerName).toBe('My Plex');
    // Default media type is movie → only movie libraries shown.
    expect(component.libraries.length).toBe(1);
    expect(component.libraries[0].title).toBe('Movies');
    expect(component.loading).toBeFalse();
  }));

  it('should show TV libraries after switching media type', fakeAsync(() => {
    activeServerService.getActive.and.returnValue(of(activeServer('plex', 'My Plex',
      [{ title: 'Movies', type: 'movie' }, { title: 'TV', type: 'show' }])));
    fixture.detectChanges();
    tick();

    component.setMediaType('tv');
    expect(component.mediaType).toBe('tv');
    expect(component.libraries.length).toBe(1);
    expect(component.libraries[0].title).toBe('TV');
  }));

  it('should detect Emby when Plex is not connected', fakeAsync(() => {
    activeServerService.getActive.and.returnValue(of(activeServer('emby', 'My Emby',
      [{ title: 'Films', type: 'movie' }])));
    fixture.detectChanges();
    tick();

    expect(component.activeSource).toBe('emby');
    expect(component.activeServerName).toBe('My Emby');
  }));

  it('should auto-select default library from preferences', fakeAsync(() => {
    preferencesService.load.and.returnValue(of({
      ...DEFAULT_PREFERENCES, defaultLibrary: 'Movies', moviesPerPage: 25, hideOwnedByDefault: true,
    }));
    activeServerService.getActive.and.returnValue(of(activeServer('plex', 'Plex',
      [{ title: 'Movies', type: 'movie' }])));
    libraryService.getMovies.and.returnValue(of({ movies: [] }));
    fixture.detectChanges();
    tick();

    expect(component.selectedLibraries).toContain('Movies');
    expect(component.itemsPerPage).toBe(25);
    expect(component.view).toBe('missing');
  }));

  it('should load items when a library is selected', fakeAsync(() => {
    activeServerService.getActive.and.returnValue(of(activeServer('plex', 'Plex',
      [{ title: 'Movies', type: 'movie' }])));
    fixture.detectChanges();
    tick();

    const mockMovies = [
      { name: 'Alien', year: 1979, overview: '', posterUrl: '', tmdbId: 348 },
      { name: 'Aliens', year: 1986, overview: '', posterUrl: '', tmdbId: 679 },
    ];
    libraryService.getMovies.and.returnValue(of({ movies: mockMovies } as any));

    component.selectedLibraries = ['Movies'];
    component.loadItems();
    tick();

    expect(component.items.length).toBe(2);
    expect(component.loadingItems).toBeFalse();
  }));

  it('filteredItems should filter by itemFilter text', () => {
    component.items = [
      { name: 'Alien', year: 1979, posterUrl: '' },
      { name: 'The Matrix', year: 1999, posterUrl: '' },
    ];
    component.itemFilter = 'alien';
    expect(component.filteredItems.length).toBe(1);
    expect(component.filteredItems[0].name).toBe('Alien');

    component.itemFilter = '';
    expect(component.filteredItems.length).toBe(2);
  });

  it('pagedItems should respect itemsPerPage and currentPage', () => {
    component.items = Array.from({ length: 75 }, (_, i) => ({ name: `Movie ${i}`, year: 2000, posterUrl: '' }));
    component.itemsPerPage = 50;
    component.currentPage = 1;
    expect(component.pagedItems.length).toBe(50);
    expect(component.totalPages).toBe(2);

    component.currentPage = 2;
    expect(component.pagedItems.length).toBe(25);
  });

  it('gives visible posters a head start and limits background loading to two at a time', fakeAsync(() => {
    const images: any[] = [];
    spyOn(window, 'Image').and.callFake(function () {
      const img = { src: '', onload: null, onerror: null, removeAttribute: jasmine.createSpy('removeAttribute') };
      images.push(img);
      return img as any;
    });
    component.posterPrefetch = true;
    component.itemsPerPage = 4;
    component.items = Array.from({ length: 8 }, (_, i) => ({ name: `Movie ${i}`, year: 2000, posterUrl: `/poster-${i}` }));
    component.prefetchNextPage();
    expect(images.length).toBe(0);
    tick(500);
    expect(images.length).toBe(2);
    expect(images.map(img => img.src)).toEqual(['/poster-4', '/poster-5']);
    expect(images[0].fetchPriority).toBe('low');
    images[0].onload();
    expect(images.length).toBe(3);
    const staleCompletion = images[1].onload;
    component.clearResults();
    expect(images[1].removeAttribute).toHaveBeenCalledWith('src');
    staleCompletion();
    expect(images.length).toBe(3);
    fixture.destroy();
  }));

  it('does not preload browse posters while scan results are being viewed', fakeAsync(() => {
    const createImage = spyOn(window, 'Image');
    component.posterPrefetch = true;
    component.itemsPerPage = 1;
    component.items = [
      { name: 'First', year: 2000, posterUrl: '/first' },
      { name: 'Next', year: 2001, posterUrl: '/next' },
    ];
    component.prefetchNextPage();
    component.scanMode = true;
    tick(500);
    expect(createImage).not.toHaveBeenCalled();
    fixture.destroy();
  }));

  it('applyFilter should group gaps by group and filter owned/ignored', () => {
    component.allGaps = [
      gap({ id: 1, name: 'Alien', groupName: 'Alien Collection', owned: true }),
      gap({ id: 2, name: 'Aliens', groupName: 'Alien Collection', owned: false }),
      gap({ id: 3, name: 'Matrix', groupName: 'Matrix Collection', owned: false }),
    ];
    component.view = 'missing';
    component.ignoredIds = new Set();

    component.applyFilter();
    expect(component.collectionGroups.length).toBe(2);
    expect(component.missingCount).toBe(2);

    component.view = 'all';
    component.applyFilter();
    const alienGroup = component.collectionGroups.find(g => g.name === 'Alien Collection');
    expect(alienGroup?.gaps.length).toBe(2);
  });

  it('filters movie results and the missing counter by library and search', () => {
    component.mediaType = 'movie';
    component.view = 'missing';
    component.allGaps = [
      gap({ id: 1, name: 'Alien', groupName: 'Alien Collection', libraries: ['Movies'] }),
      gap({ id: 2, name: 'Aliens', groupName: 'Alien Collection', libraries: ['Movies', 'Archive'] }),
      gap({ id: 3, name: 'Matrix', groupName: 'Matrix Collection', libraries: ['Archive'] }),
    ];
    component.resultLibrary = 'Movies';
    component.searchFilter = 'aliens';
    component.applyFilter();
    expect(component.missingCount).toBe(1);
    expect(component.filteredGroups.flatMap(group => group.gaps.map(item => item.id))).toEqual([2]);
    expect(component.resultLibraries).toEqual(['Archive', 'Movies']);
  });

  it('remembers the result layout and retries failed posters before using the fallback', fakeAsync(() => {
    component.setResultView('table');
    expect(localStorage.getItem(resultViewKey)).toBe('table');
    const nextFixture = TestBed.createComponent(RecommendedComponent);
    expect(nextFixture.componentInstance.resultView).toBe('table');

    const item = gap({ id: 1, posterUrl: 'https://images.test/poster.jpg' });
    const image = document.createElement('img');
    component.onPosterError({ target: image } as unknown as Event, item);
    tick(250);
    expect(image.src).toContain('retry=1');
    component.onPosterError({ target: image } as unknown as Event, item);
    tick(500);
    expect(image.src).toContain('retry=2');
    component.onPosterError({ target: image } as unknown as Event, item);
    expect(item.posterUrl).toBeNull();
  }));

  it('counts movie filters and resets them without changing the rating or sort preferences', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.mediaType = 'movie';
    component.setResultView('table');
    component.allGaps = [
      gap({ id: 1, name: 'First', libraries: ['Movies'], tmdbRating: 8, tmdbVotes: 420 }),
      gap({ id: 2, name: 'Second', libraries: ['Archive'], tmdbRating: 5, tmdbVotes: 200 }),
    ];
    component.searchFilter = 'First';
    component.resultLibrary = 'Movies';
    component.minRating = 7;
    component.minVoteCount = 100;
    component.showTmdbRatings = true;
    component.ratingSource = 'tmdb';
    component.sortBy = 'year';
    component.view = 'all';
    component.applyFilter();
    fixture.detectChanges();
    const root: HTMLElement = fixture.nativeElement;
    const toggle = root.querySelector<HTMLButtonElement>('.rating-filter-button')!;
    expect(toggle.textContent).toContain('(3)');
    toggle.click();
    fixture.detectChanges();
    expect(root.querySelector<HTMLElement>('#recFilters')!.hidden).toBeFalse();
    expect(root.querySelectorAll('.result-table .rating-chip.tmdb').length).toBe(1);
    root.querySelector<HTMLButtonElement>('.reset-filters')!.click();
    fixture.detectChanges();
    expect(component.movieFilterCount).toBe(0);
    expect(component.searchFilter).toBe('');
    expect(component.sortBy).toBe('year');
    expect(component.showTmdbRatings).toBeTrue();
    expect(root.querySelectorAll('.result-table .rating-chip.tmdb').length).toBe(2);
  });

  it('remembers TV table mode separately and filters TV franchise rows and counts by library', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.mediaType = 'tv';
    component.tvdbEnabled = true;
    component.setResultView('table');
    component.selectedLibraries = ['TV', 'Archive', 'Empty'];
    component.allGaps = [
      gap({ id: 1, name: 'Aired show', year: 2020, groupName: 'Franchise', libraries: ['TV'] }),
      gap({ id: 2, name: 'Unaired show', releaseDate: '2099-10-01', groupName: 'Franchise', libraries: ['TV'] }),
      gap({ id: 3, name: 'Undated show', year: 'N/A', groupName: 'Other franchise', libraries: ['Archive'] }),
      gap({ id: 4, name: 'Owned show', owned: true, year: 2020, groupName: 'Franchise', libraries: ['TV'] }),
    ];
    component['cacheCompletedScan'](['TV', 'Archive', 'Empty'], component.allGaps, 1);
    component.showFuture = true;
    component.resultLibrary = 'TV';
    component.applyFilter();
    fixture.detectChanges();

    const page: HTMLElement = fixture.nativeElement;
    expect(page.querySelector('.result-library')).not.toBeNull();
    expect(page.querySelector('.collection-table-toggle')?.getAttribute('aria-expanded')).toBe('true');
    expect(page.querySelector('.result-table')?.textContent).toContain('TV show');
    expect(page.querySelector('.result-table')?.textContent).toContain('Aired show');
    expect(page.querySelector('.result-table')?.textContent).not.toContain('Unaired show');
    expect(page.querySelector('.collection-ignore-btn')?.textContent?.trim()).toBe('Exclude franchise');
    expect([component.tvResultCount, component.ownedCount, component.missingCount]).toEqual([2, 1, 1]);

    component.resultLibrary = 'Archive';
    component.applyFilter();
    fixture.detectChanges();
    expect(page.querySelector('.collection-table-toggle')?.getAttribute('aria-expanded')).toBe('true');
    expect(page.querySelector('.result-table')?.textContent).toContain('Undated show');
    expect([component.tvResultCount, component.ownedCount, component.missingCount]).toEqual([1, 0, 1]);

    component.resultLibrary = 'Empty';
    component.applyFilter();
    expect(component.missingCount).toBe(0);
    expect(component.filteredGroups).toEqual([]);

    const restored = TestBed.createComponent(RecommendedComponent).componentInstance;
    expect(restored.resultView).toBe('cards');
    restored.mediaType = 'tv';
    expect(restored.resultView).toBe('table');
  });

  it('renders the responsive movie table with localized collection actions', () => {
    fixture.detectChanges();
    TestBed.inject(I18nService).use('fr');
    component.hasServer = true;
    component.mediaType = 'movie';
    component.scanMode = true;
    component.resultView = 'table';
    component.view = 'all';
    const movie = gap({
      id: 1,
      name: 'Aliens',
      year: 1986,
      groupName: 'Alien Collection',
      posterUrl: '/aliens.jpg',
    });
    component.allGaps = [movie];
    component.filteredGroups = [{ name: 'Alien Collection', gaps: [movie] }];
    expect(component.visibleGroups.length).toBe(1);
    fixture.detectChanges();

    expect(component.loadingGaps).toBeFalse();
    expect(component.scanMode).toBeTrue();
    expect(component.mediaType).toBe('movie');
    expect(component.allGaps.length).toBe(1);
    expect(component.resultView).toBe('table');
    const toggle = fixture.nativeElement.querySelector('.collection-table-toggle');
    expect(toggle.querySelector('.collection-table-poster')).toBeNull();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(fixture.nativeElement.querySelector('.result-row-poster img').getAttribute('src')).toBe('/aliens.jpg');
    toggle.click();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.result-row-title')).toBeNull();
    toggle.click();
    fixture.detectChanges();
    const table = fixture.nativeElement.querySelector('.result-table');
    expect(table).not.toBeNull();
    expect(table.querySelector('.result-row-poster .table-poster')).not.toBeNull();
    expect(table.querySelector('.result-row-title').textContent).toContain('Aliens');
    expect(table.querySelector('.result-row-year').textContent).toContain('1986');
    expect(table.querySelector('.result-row-status').textContent).toContain('Manquants');
    expect(fixture.nativeElement.querySelector('.collection-ignore-btn').textContent.trim()).toBe('Exclure la collection');
    TestBed.inject(I18nService).use('en');
  });

  it('opens table groups independently and keeps bulk actions available when collapsed', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.resultView = 'table';
    component.allGaps = [
      gap({ id: 1, name: 'First movie', groupName: 'First collection' }),
      gap({ id: 2, name: 'Second movie', groupName: 'Second collection' }),
      gap({ id: 3, name: 'Movie with artwork', groupName: 'First collection', posterUrl: '/first-collection.jpg' }),
    ];
    component.applyFilter();
    fixture.detectChanges();

    const page: HTMLElement = fixture.nativeElement;
    const [first, second] = Array.from(page.querySelectorAll<HTMLButtonElement>('.collection-table-toggle'));
    expect(first.getAttribute('aria-expanded')).toBe('true');
    expect(second.getAttribute('aria-expanded')).toBe('true');
    expect(page.querySelectorAll('.result-row-title').length).toBe(3);
    expect(page.querySelector('select.result-sort option[value="default"]')?.textContent?.trim()).toBe('Collection');
    expect(page.querySelectorAll('.result-section img').length).toBe(0);
    expect(page.querySelector('.result-row-poster img')?.getAttribute('src')).toBe('/first-collection.jpg');
    first.click();
    second.click();
    fixture.detectChanges();
    expect(page.querySelectorAll('.result-table thead').length).toBe(1);
    expect(page.querySelectorAll('.result-row-title').length).toBe(0);
    expect(first.textContent).toContain('2 titles');
    const ignoreAll = spyOn(component, 'ignoreCollection');
    page.querySelector<HTMLButtonElement>('.collection-ignore-btn')!.click();
    expect(ignoreAll).toHaveBeenCalled();
    expect(first.getAttribute('aria-expanded')).toBe('false');

    first.click();
    second.click();
    fixture.detectChanges();
    expect(page.querySelectorAll('.result-table .result-row-title').length).toBe(3);
    expect(second.getAttribute('aria-expanded')).toBe('true');

    first.click();
    fixture.detectChanges();
    expect(page.querySelector('#' + first.getAttribute('aria-controls'))!.querySelector('.result-row-title')).toBeNull();
    expect(page.querySelector('.result-table')?.textContent).toContain('Second movie');

    component.resultView = 'cards';
    fixture.detectChanges();
    expect(page.querySelector('.result-stack-toggle[aria-expanded="true"]')).toBeNull();
    component.resultView = 'table';
    fixture.detectChanges();
    expect(page.querySelector('.result-table')?.textContent).toContain('Second movie');
  });

  it('sorts whole movie collections before paging without rearranging the card stacks', () => {
    component.setResultView('table');
    component.allGaps = [
      gap({ id: 1, name: 'Zulu', groupName: 'Z' }),
      ...Array.from({ length: 51 }, (_, i) => gap({ id: i + 2, name: String(i), groupName: 'A' })),
    ];
    component.setView('all');
    component.setResultSort('default');
    expect(component.visibleGroups.map(group => group.name)).toEqual(['A']);
    component.tablePage = 2;
    expect(component.visibleGroups.map(group => group.name)).toEqual(['A', 'Z']);
    expect(component.isGroupOpen(component.visibleGroups[0])).toBeTrue();
    component.setResultSortDirection('desc');
    expect(component.visibleGroups.map(group => group.name)).toEqual(['Z', 'A']);
    component.setResultSortDirection('asc');
    component.setResultView('cards');
    expect(component.visibleGroups.map(group => group.name)).toEqual(['Z', 'A']);
  });

  it('keeps loaded posters and actions mounted when paging past 180 cards and returning', async () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.allGaps = Array.from({ length: 240 }, (_, index) => gap({
      id: index + 1, name: 'Film ' + index, groupName: 'Group ' + index,
      posterUrl: 'assets/images/imdb-logo.svg',
    }));
    component.applyFilter();
    component.renderLimit = 180;
    fixture.detectChanges();

    const page: HTMLElement = fixture.nativeElement;
    const first = page.querySelector<HTMLButtonElement>('.result-stack-toggle')!;
    const poster = first.querySelector('img')!;
    expect(poster.loading).toBe('lazy');
    component.loadMore();
    fixture.detectChanges();
    const stacks = page.querySelectorAll<HTMLButtonElement>('.result-stack-toggle');
    expect(stacks.length).toBe(240);
    const last = stacks[stacks.length - 1];
    const settle = () => new Promise<void>(resolve =>
      requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
    last.scrollIntoView({ behavior: 'instant' });
    await settle();
    expect(first.isConnected).toBeTrue();
    expect(poster.isConnected).toBeTrue();
    first.scrollIntoView({ behavior: 'instant' });
    await settle();
    expect(last.isConnected).toBeTrue();
    expect(page.querySelector('.result-stack-toggle img')).toBe(poster);
    first.click();
    fixture.detectChanges();
    expect(first.getAttribute('aria-expanded')).toBe('true');
  });

  it('previews the full group and keeps clicked stacks open independently', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.allGaps = [
      gap({ id: 1, name: 'Only missing title', groupName: 'Single result' }),
      gap({ id: 2, name: 'First title', groupName: 'Multiple results' }),
      gap({ id: 3, name: 'Second title', groupName: 'Multiple results' }),
    ];
    component.applyFilter();
    component.renderLimit = 2;
    fixture.detectChanges();

    const page: HTMLElement = fixture.nativeElement;
    const stacks = page.querySelectorAll<HTMLButtonElement>('.result-stack-toggle');
    expect(page.querySelectorAll('.collection-stack-grid > .collection-stack-tile').length).toBe(2);
    expect(page.querySelector('.collection-stack-expanded')).toBeNull();
    expect(page.querySelector('.result-card-grid')).toBeNull();
    expect(stacks[1].querySelectorAll('.result-stack-cover').length).toBe(2);
    const tile = stacks[1].closest('.collection-stack-tile')!;
    expect(tile.querySelector('.result-stack-title')?.textContent).toBe('Collection · Multiple results');
    expect(tile.querySelector('.result-stack-footer')?.textContent).toContain('2 titles');
    expect(tile.querySelector('.result-stack-footer .collection-ignore-btn')?.textContent?.trim()).toBe('Exclude collection');
    const ignoreCollection = spyOn(component, 'ignoreCollection');
    tile.querySelector<HTMLButtonElement>('.result-stack-footer .collection-ignore-btn')!.click();
    expect(ignoreCollection).toHaveBeenCalled();
    expect(stacks[1].getAttribute('aria-expanded')).toBe('false');

    stacks[1].click();
    fixture.detectChanges();
    expect(stacks[1].getAttribute('aria-expanded')).toBe('true');
    expect(stacks[1].closest('.collection-stack-tile')?.classList.contains('collection-stack-expanded')).toBeTrue();
    expect(tile.querySelector('.collection-heading .collection-ignore-btn')).not.toBeNull();
    expect(page.querySelectorAll('.result-card-grid .rec-card').length).toBe(1);
    expect(page.querySelector('.result-card-ignore')?.getAttribute('aria-label')).toBe('Exclude');

    component.loadMore();
    stacks[0].click();
    fixture.detectChanges();
    expect(page.querySelectorAll('.result-card-grid .rec-card').length).toBe(3);
    expect(stacks[0].getAttribute('aria-expanded')).toBe('true');

    stacks[1].click();
    fixture.detectChanges();
    expect(stacks[1].getAttribute('aria-expanded')).toBe('false');
    expect(stacks[1].closest('.collection-stack-tile')?.classList.contains('collection-stack-expanded')).toBeFalse();
    expect(page.querySelectorAll('.result-card-grid .rec-card').length).toBe(1);
  });

  it('shows only excluded titles in Exclusions and hides them from All', () => {
    component.allGaps = [
      gap({ id: 1, name: 'Movie A', groupName: 'Coll', owned: false }),
      gap({ id: 2, name: 'Movie B', groupName: 'Coll', owned: false }),
    ];
    component.ignoredIds = new Set([1]);
    component.view = 'all';

    component.applyFilter();
    expect(component.filteredGroups.length).toBe(1);
    expect(component.filteredGroups[0].gaps.length).toBe(1);
    expect(component.filteredGroups[0].gaps[0].id).toBe(2);
    component.showExclusions = true;
    component.applyFilter();
    expect(component.filteredGroups[0].gaps.map(item => item.id)).toEqual([1]);
  });

  for (const provider of ['movie', 'tvdb', 'tmdb'] as const) {
    if (provider !== 'movie') {
      it(`filters ${provider} by year and group across both tabs`, () => {
        component.setMediaType('tv', false);
        component.tvProvider = provider;
        component.allGaps = [
          gap({ id: 1, groupName: 'A', year: '2015' }),
          gap({ id: 2, groupName: 'A', year: '2016' }),
          gap({ id: 3, groupName: 'B', year: '2015' }),
          gap({ id: 4, groupName: 'A', year: '2015' }),
        ];
        component.ignoredIds = new Set([4]);
        component.seriesGroup = 'A';
        component.seriesYear = '2015';
        component.setView('all');
        expect(component.tvResultCount).toBe(1);
        expect(component.exclusionCount).toBe(1);
        component.displayExclusions();
        expect(component.filteredGroups[0].gaps[0].id).toBe(4);
        component.resetSeriesFilters();
        expect(component.tvResultCount).toBe(3);
      });
    }

    it(`filters ${provider} exclusions by library while preserving shared and historical titles`, () => {
      if (provider !== 'movie') {
        component.setMediaType('tv', false);
        component.tvProvider = provider;
      }
      component.setResultView('table');
      component.allGaps = [
        gap({ id: 1, name: 'Match B', groupName: 'Shared group', libraries: ['Movies'] }),
        gap({ id: 2, name: 'Match C', groupName: 'Shared group', libraries: ['Animated'] }),
        gap({ id: 3, name: 'Match A', groupName: 'Shared group', libraries: ['Movies', 'Animated'] }),
        gap({ id: 4, name: 'Other title', groupName: 'Shared group', libraries: ['Movies'] }),
        gap({ id: 5, name: 'Match result', groupName: 'Unexcluded', libraries: ['Movies'] }),
      ];
      component.ignoredIds = new Set([1, 2, 3, 4, 99]);
      component.selectedLibraries = ['Animated'];
      component.resultLibrary = 'Movies';
      component.setView('all');
      expect(component.filteredGroups.flatMap(group => group.gaps.map(item => item.id))).toEqual([5]);

      component.displayExclusions();
      component.searchFilter = 'match';
      component.setResultSort('name');
      const visibleIds = () => component.visibleGroups.flatMap(group => group.gaps.map(item => item.id));
      expect(visibleIds()).toEqual([3, 1]);
      expect(component.exclusionCount).toBe(2);
      expect(component.resultEntryCount).toBe(2);
      expect(component.resultLibrary).toBe('Movies');
      expect(component.selectedLibraries).toEqual(['Animated']);

      component.setView('all');
      expect(component.resultLibrary).toBe('Movies');
      component.displayExclusions();
      component.resultLibrary = 'Animated';
      component.applyFilter();
      expect(visibleIds()).toEqual([3, 2]);

      component.resultLibrary = '';
      component.searchFilter = '';
      component.applyFilter();
      const shared = component.filteredGroups.find(group => group.name === 'Shared group');
      expect(shared?.gaps.map(item => item.id)).toEqual([3, 1, 2, 4]);
      expect(visibleIds()).toContain(99);
    });
  }

  it('restores only titles in the filtered collection, including those on other pages', () => {
    component.setResultView('table');
    component.allGaps = [
      ...Array.from({ length: 51 }, (_, index) => gap({
        id: index + 1, name: `Title ${index + 1}`, groupName: 'Collection', libraries: ['Movies'],
      })),
      gap({ id: 51, name: 'Title 51', groupName: 'Another occurrence', libraries: ['Animated'] }),
      gap({ id: 52, name: 'Out of scope', groupName: 'Collection', libraries: ['Animated'] }),
    ];
    const matchingIds = Array.from({ length: 51 }, (_, index) => index + 1);
    component.ignoredIds = new Set([...matchingIds, 52, 99]);
    component.resultLibrary = 'Movies';
    component.displayExclusions();
    expect(component.resultEntryCount).toBe(51);
    component.tablePage = 2;
    expect(component.visibleGroups[0].gaps.map(item => item.id)).toEqual([51]);

    const failed = new Subject<any>();
    recommendationService.removeIgnoredBulk.and.returnValues(failed, of({}));
    component.unignoreCollection(component.visibleGroups[0], new Event('click'));
    expect(component.groupExclusionMessage).toContain('Restore 51 excluded titles in “Collection”?');
    expect(component.groupExclusionMessage).toContain('including Animated, Movies');
    component.onGroupExclusionConfirm();
    expect(recommendationService.removeIgnoredBulk).toHaveBeenCalledOnceWith(matchingIds);
    failed.error(new Error('offline'));
    expect(component.ignoredIds).toEqual(new Set([...matchingIds, 52, 99]));
    expect(component.tablePage).toBe(2);

    component.unignoreCollection(component.visibleGroups[0], new Event('click'));
    component.onGroupExclusionConfirm();
    expect(component.ignoredIds).toEqual(new Set([52, 99]));
    expect(component.exclusionCount).toBe(0);
    expect(component.tablePage).toBe(1);
  });

  it('warns before restoring a shared title and shows unattributed exclusions in All Libraries', async () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.setResultView('table');
    const shared = gap({ id: 1, name: 'Shared title', groupName: 'Collection', libraries: ['Movies', 'Animated'] });
    component.allGaps = [
      shared, gap({ id: 2, name: 'Animated title', groupName: 'Collection', libraries: ['Animated'] }),
    ];
    component.ignoredIds = new Set([1, 2, 99]);
    component.resultLibrary = 'Movies';
    component.setResultSort('name');
    component.displayExclusions();
    recommendationService.removeIgnored.and.returnValue(of({}));
    fixture.detectChanges();
    await fixture.whenStable();
    const page: HTMLElement = fixture.nativeElement;
    const frame = window.frameElement as HTMLElement | null;
    const originalWidth = frame?.style.width;
    try {
      for (const width of [null, 390]) {
        if (width && !frame) continue;
        if (width) {
          frame!.style.width = `${width}px`;
          expect(window.innerWidth).toBe(width);
        }
        expect(page.querySelector<HTMLSelectElement>('.result-library')?.value).toBe('Movies');
        expect(page.querySelector('.result-table')?.textContent).toContain('Shared title');
        expect(page.querySelector('.result-table')?.textContent).not.toContain('Animated title');
      }
      page.querySelector<HTMLButtonElement>('.result-row-actions button')!.click();
      expect(component.groupExclusionMessage).toContain('Restore “Shared title”?');
      expect(component.groupExclusionMessage).toContain('including Animated, Movies');
      expect(recommendationService.removeIgnored).not.toHaveBeenCalled();
      component.onGroupExclusionConfirm();
      expect(recommendationService.removeIgnored).toHaveBeenCalledOnceWith(1);

      component.setView('all');
      expect(component.filteredGroups[0].gaps).toEqual([shared]);
      component.displayExclusions();
      component.resultLibrary = '';
      component.applyFilter();
      fixture.detectChanges();
      expect(page.textContent).toContain('Library information unavailable');
      const historical = component.visibleGroups.flatMap(group => group.gaps).find(item => item.id === 99)!;
      component.toggleIgnore(historical, new Event('click'));
      expect(recommendationService.removeIgnored).toHaveBeenCalledWith(99);
      expect(component.ignoredIds).toEqual(new Set([2]));
    } finally {
      if (frame) frame.style.width = originalWidth ?? '';
    }
  });

  it('keeps each movie exactly once across page boundaries with synchronized top and bottom pagers', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.setResultView('table');
    component.setResultSort('name');
    const page: HTMLElement = fixture.nativeElement;
    for (const size of [0, 1, 49, 50, 51, 100, 101, 1001]) {
      component.allGaps = Array.from({ length: size }, (_, i) =>
        gap({ id: i + 1, name: String(i).padStart(4, '0'), groupName: i % 2 ? 'B' : 'A' }));
      component.setView('all');
      const ids: number[] = [];
      for (let offset = 0; offset < size; offset += 50) {
        component.tablePage = offset / 50 + 1;
        ids.push(...component.visibleGroups.flatMap(group => group.gaps.map(movie => movie.id)));
      }
      expect(ids).toEqual(component.allGaps.map(movie => movie.id));
      expect(component.resultEntryCount).toBe(size);
      if (size === 100) {
        fixture.detectChanges();
        expect(page.querySelectorAll('app-result-pagination').length).toBe(2);
        expect(page.querySelectorAll('.result-table thead').length).toBe(1);
        expect(page.querySelectorAll('.result-row-title').length).toBe(50);
        page.querySelector<HTMLButtonElement>('.collection-ignore-btn')!.click();
        expect(component.pendingGroupExclusion?.ids).toEqual(ids.filter(id => id % 2 === 1));
        component.pendingGroupExclusion = null;
      }
    }
  });

  it('keeps the collection context and page after a failed bulk exclusion in global order', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.setResultView('table');
    component.allGaps = Array.from({ length: 51 }, (_, i) =>
      gap({ id: i + 1, name: String(i).padStart(2, '0'), groupName: i % 2 ? 'B' : 'A', libraries: ['Cinema'] }));
    component.setView('all');
    component.setResultSort('name');
    component.tablePage = 2;
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    expect(page.querySelector('.result-libraries')?.textContent).toContain('Library · Cinema');
    const failed = new Subject<void>();
    recommendationService.addIgnoredBulk.and.returnValue(failed);
    page.querySelector<HTMLButtonElement>('.collection-ignore-btn')!.click();
    expect(component.pendingGroupExclusion?.name).toBe('A');
    component.onGroupExclusionConfirm();
    expect(recommendationService.addIgnoredBulk).toHaveBeenCalledOnceWith(
      Array.from({ length: 26 }, (_, i) => 2 * i + 1));
    failed.error(new Error('offline'));
    fixture.detectChanges();
    expect(component.ignoredIds.size).toBe(0);
    expect(component.tablePage).toBe(2);
    expect(page.querySelector('.table-movie-link')?.textContent).toContain('50');
    expect(component.groupExclusionSaving).toBeFalse();
    expect(component.errorMessage).toBeTruthy();
  });

  it('filters excluded movies by genre and rating while retaining unknown legacy data', () => {
    component.allGaps = [
      gap({ id: 1, year: 2010, genreIds: [3], tmdbRating: 8, libraries: ['Cinema'] }),
      gap({ id: 2, year: 2010, genreIds: [3], tmdbRating: 4 }),
      gap({ id: 3, year: 2010, genreIds: [5], tmdbRating: 9 }),
    ];
    component.ignoredIds = new Set([1, 2, 3, 4]);
    component.ratingSource = 'tmdb';
    component.minRating = 6;
    component.genreFilter = 3;
    component.displayExclusions();
    expect(component.visibleGroups.flatMap(group => group.gaps.map(movie => movie.id))).toEqual([1, 4]);
    expect(component.exclusionCount).toBe(2);
    expect(component.ratingHiddenCount).toBe(1);
    component.setView('all');
    expect(component.resultEntryCount).toBe(0);
  });

  it('orders movie ratings and votes across groups, keeping missing metadata last', () => {
    component.setResultView('table');
    component.ratingSource = 'tmdb';
    component.allGaps = [
      gap({ id: 1, groupName: 'A', tmdbRating: 8, tmdbVotes: 99 }),
      gap({ id: 2, groupName: 'A', tmdbRating: 6, tmdbVotes: 12 }),
      gap({ id: 3, groupName: 'B', tmdbRating: 7, tmdbVotes: 58 }),
      gap({ id: 4, groupName: 'B' }),
    ];
    const ids = () => component.visibleGroups.flatMap(group => group.gaps.map(movie => movie.id));
    component.setResultSort('rating');
    component.setResultSortDirection('desc');
    expect(ids()).toEqual([1, 3, 2, 4]);
    component.setResultSort('votes');
    component.setResultSortDirection('asc');
    expect(ids()).toEqual([2, 3, 1, 4]);
  });

  it('paginates table rows across group boundaries and resets on search', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.setResultView('table');
    component.allGaps = Array.from({ length: 105 }, (_, index) =>
      gap({ id: index + 1, name: 'Title ' + (index + 1), groupName: index < 70 ? 'First' : 'Second' }));
    component.applyFilter();
    fixture.detectChanges();

    const page: HTMLElement = fixture.nativeElement;
    const [picker, bottom] = Array.from(page.querySelectorAll<HTMLSelectElement>('app-result-pagination select'));
    const ids = () => component.visibleGroups.flatMap(group => group.gaps.map(item => item.id));
    expect(ids()).toEqual(Array.from({ length: 50 }, (_, index) => index + 1));
    picker.value = '2';
    picker.dispatchEvent(new Event('change'));
    fixture.detectChanges();
    expect(ids()).toEqual(Array.from({ length: 50 }, (_, index) => index + 51));
    expect(bottom.value).toBe('2');
    bottom.closest('app-result-pagination')!.querySelector<HTMLButtonElement>('button[aria-label="Last page"]')!.click();
    fixture.detectChanges();
    expect(picker.value).toBe('3');
    expect(ids()).toEqual([101, 102, 103, 104, 105]);
    page.querySelector<HTMLButtonElement>('app-result-pagination button[aria-label="First page"]')!.click();
    expect(component.tablePage).toBe(1);
    component.tablePage = 2;
    component.searchFilter = 'Title 104';
    component.applyFilter();
    expect(component.tablePage).toBe(1);
    expect(ids()).toEqual([104]);
    fixture.detectChanges();
    expect(picker.disabled).toBeTrue();
    expect(bottom.disabled).toBeTrue();
    expect(bottom.value).toBe('1');
    expect(getComputedStyle(picker).backgroundColor).toBe('rgb(38, 38, 38)');
    expect(getComputedStyle(picker).color).toBe('rgb(181, 181, 181)');
  });

  it('sorts movies across collections in one table with scoped group actions', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.setResultView('table');
    component.allGaps = [
      gap({ id: 1, name: 'Alpha', groupName: 'A' }),
      gap({ id: 2, name: 'Zulu', groupName: 'A' }),
      gap({ id: 3, name: 'Bravo', groupName: 'B' }),
    ];
    component.setView('all');
    component.sortDirection = 'asc';
    component.setResultSort('name');
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    const tableTitles = () => Array.from(page.querySelectorAll('.result-table .result-row-title a'), link => link.textContent!.trim());
    expect(tableTitles()).toEqual(['Alpha', 'Bravo', 'Zulu']);
    expect(page.querySelectorAll('.result-table').length).toBe(1);
    expect(page.querySelectorAll('.result-table thead').length).toBe(1);
    expect(page.querySelectorAll('.result-row-actions .collection-ignore-btn').length).toBe(3);
    expect(page.querySelector('.result-row-actions .collection-ignore-btn')?.textContent?.trim()).toBe('Exclude collection');
    expect(page.querySelector('.result-row-title button')).toBeNull();
    expect(Array.from(page.querySelectorAll('.collection-table-title'), title => title.textContent)).toEqual(['Collection · A', 'Collection · B', 'Collection · A']);

    component.sortDirection = 'desc';
    component.onResultFilterChange();
    fixture.detectChanges();
    expect(tableTitles()).toEqual(['Zulu', 'Bravo', 'Alpha']);

    component.setResultView('cards');
    expect(component.visibleGroups.map(group => group.gaps.map(item => item.name))).toEqual([['Zulu', 'Alpha'], ['Bravo']]);
    component.setResultView('table');
    fixture.detectChanges();
    recommendationService.addIgnoredBulk.and.returnValue(of({}));
    page.querySelector<HTMLButtonElement>('.collection-ignore-btn')!.click();
    fixture.detectChanges();
    const dialog = fixture.debugElement.queryAll(By.directive(MockConfirmModalComponent))
      .map(element => element.componentInstance as MockConfirmModalComponent)
      .find(modal => modal.visible)!;
    expect(dialog.message).toBe('Exclude 2 titles in “A” from gap results?');
    expect(recommendationService.addIgnoredBulk).not.toHaveBeenCalled();
    expect(tableTitles()).toEqual(['Zulu', 'Bravo', 'Alpha']);
    dialog.confirmed.emit();
    expect(recommendationService.addIgnoredBulk).toHaveBeenCalledOnceWith([2, 1]);
    fixture.detectChanges();
    expect(tableTitles()).toEqual(['Bravo']);

    component.displayExclusions();
    fixture.detectChanges();
    expect(tableTitles()).toEqual(['Zulu', 'Alpha']);
    expect(page.querySelector('.result-row-actions .collection-ignore-btn')?.textContent?.trim()).toBe('Restore collection');
    expect(page.querySelectorAll('.result-table').length).toBe(1);
  });

  it('counts eligible collection titles across pages and lets the user cancel', () => {
    component.setResultView('table');
    component.allGaps = Array.from({ length: 53 }, (_, index) => gap({
      id: index + 1, groupName: 'Collection', owned: index === 52,
    }));
    component.setView('all');
    component.tablePage = 2;
    const group = component.visibleGroups[0];
    expect(group.gaps.length).toBe(3);

    component.ignoreCollection(group, new Event('click'));
    fixture.detectChanges();
    const dialog = fixture.debugElement.queryAll(By.directive(MockConfirmModalComponent))
      .map(element => element.componentInstance as MockConfirmModalComponent)
      .find(modal => modal.visible)!;
    expect(dialog.message).toBe('Exclude 52 titles in “Collection” from gap results?');
    dialog.cancelled.emit();
    expect(component.pendingGroupExclusion).toBeNull();
    expect(recommendationService.addIgnoredBulk).not.toHaveBeenCalled();
    expect(component.ignoredIds.size).toBe(0);
  });

  it('confirms TV bulk restoration and keeps exclusions when the provider request fails', () => {
    component.setMediaType('tv', false);
    component.tvProvider = 'tmdb';
    component.allGaps = [
      gap({ id: 1, name: 'One', groupName: 'Franchise' }),
      gap({ id: 2, name: 'Two', groupName: 'Franchise' }),
    ];
    component.ignoredIds = new Set([1, 2]);
    component.displayExclusions();
    const response = new Subject<any>();
    tvdbService.removeIgnoredBulk.and.returnValues(response, of({}));

    component.unignoreCollection(component.visibleGroups[0], new Event('click'));
    expect(component.groupExclusionMessage).toBe('Restore 2 excluded titles in “Franchise”?');
    expect(tvdbService.removeIgnoredBulk).not.toHaveBeenCalled();
    component.onGroupExclusionConfirm();
    expect(tvdbService.removeIgnoredBulk).toHaveBeenCalledOnceWith([1, 2], 'tmdb');
    expect(component.ignoredIds).toEqual(new Set([1, 2]));
    response.error(new Error('offline'));
    expect(component.ignoredIds).toEqual(new Set([1, 2]));
    expect(component.errorMessage).toContain('Could not update the exclusions');
    expect(component.groupExclusionSaving).toBeFalse();

    component.unignoreCollection(component.visibleGroups[0], new Event('click'));
    component.onGroupExclusionConfirm();
    expect(tvdbService.removeIgnoredBulk).toHaveBeenCalledTimes(2);
    expect(component.ignoredIds.size).toBe(0);
  });

  it('paginates a global TV year sort and keeps unknown years last in both directions', () => {
    component.setMediaType('tv', false);
    component.setResultView('table');
    component.allGaps = [
      ...Array.from({ length: 49 }, (_, index) => gap({
        id: index + 1, name: `Early ${index + 1}`, year: 2000, groupName: 'A',
      })),
      gap({ id: 51, name: 'Late', year: 2020, groupName: 'A' }),
      gap({ id: 50, name: 'Middle', year: 2010, groupName: 'B' }),
      gap({ id: 52, name: 'Unknown', year: 'N/A', groupName: 'B' }),
    ];
    component.setView('all');
    component.sortDirection = 'asc';
    component.setResultSort('year');
    const visible = () => component.visibleGroups.flatMap(group => group.gaps.map(item => item.id));
    expect(component.resultEntryCount).toBe(52);
    expect(visible()).toEqual(Array.from({ length: 50 }, (_, index) => index + 1));
    component.tablePage = 2;
    expect(visible()).toEqual([51, 52]);

    component.sortDirection = 'desc';
    component.onResultFilterChange();
    expect(visible().slice(0, 2)).toEqual([51, 50]);
    component.tablePage = 2;
    expect(visible()).toEqual([49, 52]);
  });

  it('sorts all movies from the Year header and synchronizes the selector', async () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.setResultView('table');
    component.allGaps = [
      gap({ id: 1, name: 'Newest', year: 2024, groupName: 'A' }),
      gap({ id: 2, name: 'Oldest', year: 2000, groupName: 'A' }),
      gap({ id: 3, name: 'Middle', year: 2018, groupName: 'B' }),
      gap({ id: 4, name: 'Earlier', year: 2010, groupName: 'B' }),
    ];
    component.setView('all');
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    expect(page.querySelectorAll('.result-section').length).toBe(2);
    fixture.detectChanges();
    const yearButton = () => page.querySelector<HTMLButtonElement>('[data-sort="year"]')!;
    expect(page.querySelector('[data-sort="name"]')?.textContent).toContain('Movie');
    const years = () => Array.from(page.querySelectorAll('.result-row-year'), cell => Number(cell.textContent));

    preferencesService.save.calls.reset();
    yearButton().click();
    fixture.detectChanges();
    await fixture.whenStable();
    expect(years()).toEqual([2000, 2010, 2018, 2024]);
    expect(yearButton().closest('th')?.getAttribute('aria-sort')).toBe('ascending');
    expect(page.querySelectorAll('[data-sort="year"]').length).toBe(1);
    expect(page.querySelector<HTMLSelectElement>('.result-sort')?.value).toBe('year');

    yearButton().click();
    fixture.detectChanges();
    expect(years()).toEqual([2024, 2018, 2010, 2000]);
    expect(yearButton().closest('th')?.getAttribute('aria-sort')).toBe('descending');
    expect(preferencesService.save).toHaveBeenCalled();
  });

  it('reverses all years when the global sort splits a collection', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.setResultView('table');
    component.allGaps = [
      gap({ id: 1, name: 'The Empire Strikes Back', year: 1980, groupName: 'Star Wars Collection' }),
      gap({ id: 2, name: 'Return of the Jedi', year: 1983, groupName: 'Star Wars Collection' }),
      gap({ id: 3, name: 'Top Gun', year: 1986, groupName: 'Top Gun Collection' }),
      gap({ id: 4, name: 'The Force Awakens', year: 2015, groupName: 'Star Wars Collection' }),
      gap({ id: 5, name: 'The Last Jedi', year: 2017, groupName: 'Star Wars Collection' }),
    ];
    component.setView('all');
    component.setResultSort('year');
    component.setResultSortDirection('asc');
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    const sectionYears = () => Array.from(page.querySelectorAll('.result-table'), table =>
      Array.from(table.querySelectorAll('.result-row-year'), cell => Number(cell.textContent)));
    expect(sectionYears()).toEqual([[1980, 1983, 1986, 2015, 2017]]);

    page.querySelector<HTMLButtonElement>('[data-sort="year"]')!.click();
    fixture.detectChanges();
    expect(sectionYears()).toEqual([[2017, 2015, 1986, 1983, 1980]]);
    expect(Array.from(page.querySelectorAll('[data-sort="year"]'), button =>
      button.closest('th')?.getAttribute('aria-sort'))).toEqual(['descending']);
    expect(component.sortDirection).toBe('desc');
  });

  for (const provider of ['tmdb', 'tvdb'] as const) {
    it(`keeps both pagers and the full ${provider} group scope when sorting across pages`, () => {
      fixture.detectChanges();
      component.hasServer = true;
      component.setMediaType('tv', false);
      component.tvProvider = provider;
      component.scanMode = true;
      component.setResultView('table');
      component.allGaps = component['normalizeGaps'](Array.from({ length: 51 }, (_, i) => ({
        tvdbId: 100 + i, tmdbId: 200 + i, name: String(i).padStart(2, '0'), year: 2020,
        franchiseName: i % 2 ? 'JAG' : 'Breaking Bad',
        recommendationSource: i % 2 ? 'NCIS' : 'Dexter', libraries: ['Shows'],
      })));
      component.setView('missing');
      component.setResultSort('default');
      fixture.detectChanges();
      const page: HTMLElement = fixture.nativeElement;
      const isTmdb = provider === 'tmdb';
      const group = isTmdb ? 'Recommended from Dexter' : 'Breaking Bad';
      const [top, bottom] = Array.from(page.querySelectorAll<HTMLSelectElement>('.page-picker'));
      expect(page.querySelectorAll('.result-table thead').length).toBe(1);
      expect(page.querySelectorAll('.collection-table-toggle').length).toBe(2);
      expect(page.querySelector('.collection-table-toggle')?.textContent).toContain(group);
      expect(page.querySelector('.result-sort option[value="default"]')?.textContent?.trim())
        .toBe(isTmdb ? 'Source show' : 'Franchise');
      expect(page.querySelector('.result-row-title')?.textContent).toContain(isTmdb ? 'Shows · TMDB' : 'Shows · TheTVDB');
      component.setResultSort('name');
      fixture.detectChanges();
      expect(page.querySelectorAll('.result-row-title').length).toBe(50);
      expect(page.querySelectorAll('.result-table thead').length).toBe(1);
      bottom.value = '2';
      bottom.dispatchEvent(new Event('change'));
      fixture.detectChanges();
      expect(top.value).toBe('2');
      expect(page.querySelector('.result-row-title')?.textContent).toContain(group);
      const action = page.querySelector<HTMLButtonElement>('.result-row-actions .collection-ignore-btn')!;
      action.click();
      expect(component.pendingGroupExclusion?.name).toBe(group);
      expect(tvdbService.addIgnoredBulk).not.toHaveBeenCalled();
      tvdbService.addIgnoredBulk.and.returnValue(of({}));
      component.onGroupExclusionConfirm();
      expect(tvdbService.addIgnoredBulk).toHaveBeenCalledOnceWith(
        Array.from({ length: 26 }, (_, i) => (isTmdb ? 200 : 100) + 2 * i), provider);
      component.displayExclusions();
      fixture.detectChanges();
      expect(page.querySelectorAll('.result-row-title').length).toBe(26);
      expect(page.querySelectorAll('.page-picker:disabled').length).toBe(2);
      expect(page.querySelectorAll('.result-table thead').length).toBe(1);
    });
  }

  it('keeps repeated TMDB recommendations and counts the exclusion rule once', () => {
    component.setMediaType('tv', false);
    component.tvProvider = 'tmdb';
    component.setResultView('table');
    component.allGaps = component['normalizeGaps'](['Breaking Bad', 'Ozark'].map((source, i) => ({
      name: 'Better Call Saul', year: 2015, tmdbId: 42, tvdbId: 123,
      recommendationSource: source, libraries: [i ? 'Archive' : 'Shows'],
    })));
    component.ignoredIds = new Set([42]);
    component.displayExclusions();
    expect(component.resultEntryCount).toBe(2);
    expect(component.exclusionCount).toBe(1);
    expect(component.visibleGroups.map(group => group.name)).toEqual(['Recommended from Breaking Bad', 'Recommended from Ozark']);
    component.resultLibrary = 'Archive';
    component.applyFilter();
    expect(component.resultEntryCount).toBe(1);
    expect(component.visibleGroups[0].name).toBe('Recommended from Ozark');
  });

  it('sorts all TV rows from a single header without reordering them by franchise', async () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.setMediaType('tv', false);
    component.scanMode = true;
    component.setResultView('table');
    component.allGaps = [
      gap({ id: 1, name: 'Zulu', year: 2023, groupName: 'First' }),
      gap({ id: 2, name: 'Alpha', year: 2022, groupName: 'First' }),
      gap({ id: 3, name: 'Aaron', year: 2021, groupName: 'Second' }),
      gap({ id: 4, name: 'Echo', year: 2020, groupName: 'First' }),
      gap({ id: 5, name: 'Bravo', year: 2019, groupName: 'First' }),
    ];
    component.setView('all');
    component.sortDirection = 'desc';
    component.setResultSort('year');
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    const titleButton = () => page.querySelector<HTMLButtonElement>('[data-sort="name"]')!;
    const titles = () => Array.from(page.querySelectorAll('.result-table'), table =>
      Array.from(table.querySelectorAll('.result-row-title a'), cell => cell.textContent!.trim()));
    expect(titleButton().textContent).toContain('TV show');

    titleButton().click();
    fixture.detectChanges();
    await fixture.whenStable();
    expect(titles()).toEqual([['Aaron', 'Alpha', 'Bravo', 'Echo', 'Zulu']]);
    expect(titleButton().closest('th')?.getAttribute('aria-sort')).toBe('ascending');
    expect(page.querySelector<HTMLSelectElement>('.result-sort')?.value).toBe('name');

    titleButton().click();
    fixture.detectChanges();
    expect(titles()).toEqual([['Zulu', 'Echo', 'Bravo', 'Alpha', 'Aaron']]);
    expect(titleButton().closest('th')?.getAttribute('aria-sort')).toBe('descending');

    component.setResultSort('year');
    component.setResultSortDirection('asc');
    fixture.detectChanges();
    expect(titles()).toEqual([['Bravo', 'Echo', 'Aaron', 'Alpha', 'Zulu']]);
    expect(titleButton().closest('th')?.getAttribute('aria-sort')).toBe('none');
  });

  it('sorts movies before pagination and returns to the first page', () => {
    component.setResultView('table');
    component.allGaps = [
      ...Array.from({ length: 52 }, (_, index) => gap({
        id: index + 1, name: `Title ${String(52 - index).padStart(2, '0')}`, groupName: 'A',
      })),
      gap({ id: 53, name: 'Other collection', groupName: 'B' }),
    ];
    component.setView('all');
    component.tablePage = 2;
    const names = () => component.visibleGroups.flatMap(group => group.gaps.map(item => item.name));
    expect(names()).toEqual(['Title 02', 'Title 01', 'Other collection']);
    component.toggleTableSort('name');
    expect(component.tablePage).toBe(1);
    expect(names()[0]).toBe('Other collection');
    expect(names().at(-1)).toBe('Title 49');
    component.tablePage = 2;
    expect(names()).toEqual(['Title 50', 'Title 51', 'Title 52']);
  });

  it('remembers result and exclusion pages and clamps the exclusion page after restoration', () => {
    component.setResultView('table');
    component.allGaps = Array.from({ length: 102 }, (_, index) =>
      gap({ id: index + 1, name: `Title ${index + 1}`, groupName: 'Collection' }));
    component.ignoredIds = new Set(component.allGaps.slice(0, 51).map(item => item.id));
    component.setView('all');
    component.tablePage = 2;

    component.displayExclusions();
    expect(component.tablePage).toBe(1);
    component.tablePage = 2;
    component.setResultView('cards');
    component.setResultView('table');
    expect(component.tablePage).toBe(2);
    component.setView('all');
    expect(component.tablePage).toBe(2);
    component.setResultView('cards');
    component.setResultView('table');
    expect(component.tablePage).toBe(2);
    component.displayExclusions();
    expect(component.tablePage).toBe(2);

    recommendationService.removeIgnored.and.returnValue(of({}));
    component.toggleIgnore(component.visibleGroups[0].gaps[0], new Event('click'));
    expect(component.resultEntryCount).toBe(50);
    expect(component.tablePage).toBe(1);
    component.setView('all');
    expect(component.tablePage).toBe(2);
  });

  it('applyFilter should hide future releases when showFuture is false', () => {
    const future = '2099-12-31';
    const past = '1999-01-01';
    component.allGaps = [
      gap({ id: 1, name: 'Released', year: '1999', releaseDate: past, groupName: 'C', owned: false }),
      gap({ id: 2, name: 'Future', year: '2099', releaseDate: future, groupName: 'C', owned: false }),
      gap({ id: 3, name: 'Unknown date', year: 'N/A', releaseDate: '', groupName: 'C', owned: false }),
      gap({ id: 4, name: 'Owned future', year: '2099', releaseDate: future, groupName: 'C', owned: true }),
      gap({ id: 5, name: 'Future year only', year: '2099', groupName: 'C', owned: false }),
      gap({ id: 6, name: 'Past year only', year: '1999', groupName: 'C', owned: false }),
      gap({ id: 7, name: 'Missing date', year: '', groupName: 'C', owned: false }),
      gap({ id: 8, name: 'Owned unknown date', year: 'N/A', groupName: 'C', owned: true }),
    ];
    component.ignoredIds = new Set();
    component.view = 'all';
    component.showFuture = false;

    component.applyFilter();
    const titles = component.filteredGroups.flatMap(g => g.gaps.map(x => x.name));
    expect(titles).toContain('Released');
    expect(titles).toContain('Owned future');
    expect(titles).not.toContain('Future');
    expect(titles).not.toContain('Unknown date');
    expect(titles).not.toContain('Missing date');
    expect(titles).toContain('Owned unknown date');
    expect(titles).toContain('Past year only');
    expect(titles).not.toContain('Future year only');
    expect(component.missingCount).toBe(2);

    component.showFuture = true;
    component.applyFilter();
    expect(component.filteredGroups.flatMap(g => g.gaps).length).toBe(8);
    expect(component.missingCount).toBe(6);
  });

  it('toggleIgnore should request confirmation before ignoring an item', () => {
    const g = gap({ id: 42, name: 'Test', groupName: 'C', owned: false });
    component.allGaps = [g];
    component.ignoredIds = new Set();
    recommendationService.addIgnored.and.returnValue(of({}));

    const event = new Event('click');
    component.toggleIgnore(g, event);

    expect(component.pendingIgnoreGap).toBe(g);
    expect(component.ignoreConfirmationMessage).toContain('Test');
    expect(component.ignoredIds.has(42)).toBeFalse();
    expect(recommendationService.addIgnored).not.toHaveBeenCalled();

    component.onIgnoreConfirm();

    expect(component.pendingIgnoreGap).toBeNull();
    expect(component.ignoredIds.has(42)).toBeTrue();
    expect(recommendationService.addIgnored).toHaveBeenCalledWith(42);
  });

  it('onIgnoreCancel should leave the item unignored', () => {
    const g = gap({ id: 42, name: 'Test', groupName: 'C', owned: false });
    component.pendingIgnoreGap = g;
    component.ignoredIds = new Set();

    component.onIgnoreCancel();

    expect(component.pendingIgnoreGap).toBeNull();
    expect(component.ignoredIds.has(42)).toBeFalse();
    expect(recommendationService.addIgnored).not.toHaveBeenCalled();
  });

  it('toggleIgnore should unignore an ignored item without confirmation', () => {
    const g = gap({ id: 42, name: 'Test', groupName: 'C', owned: false });
    component.allGaps = [g];
    component.ignoredIds = new Set([42]);
    recommendationService.removeIgnored.and.returnValue(of({}));

    const event = new Event('click');
    component.toggleIgnore(g, event);

    expect(component.pendingIgnoreGap).toBeNull();
    expect(component.ignoredIds.has(42)).toBeFalse();
    expect(recommendationService.removeIgnored).toHaveBeenCalledWith(42);
  });

  it('toggleLibrarySelection should add/remove from selectedLibraries', () => {
    component.selectedLibraries = ['Movies'];
    component.toggleLibrarySelection('TV');
    expect(component.selectedLibraries).toEqual(['Movies', 'TV']);

    component.toggleLibrarySelection('Movies');
    expect(component.selectedLibraries).toEqual(['TV']);
  });

  it('clearResults should reset all result state', () => {
    component.selectedItem = { name: 'Test', year: 2020, posterUrl: '' };
    component.scanMode = true;
    component.allGaps = [gap({ id: 1, name: 'X', groupName: 'C', owned: false })];
    component.errorMessage = 'some error';

    component.clearResults();

    expect(component.selectedItem).toBeNull();
    expect(component.scanMode).toBeFalse();
    expect(component.allGaps).toEqual([]);
    expect(component.collectionGroups).toEqual([]);
    expect(component.errorMessage).toBe('');
  });

  it('scanLibrary with freshScan=true should show confirmation first', () => {
    component.scanLibrary(true);
    expect(component.showFreshScanConfirm).toBeTrue();
  });

  it('movie scans do not change scheduled notification thresholds', fakeAsync(() => {
    component.mediaType = 'movie';
    component.activeSource = 'plex';
    component.selectedLibraries = ['Movies'];
    component.minRating = 6.5;
    component.minVoteCount = 200;

    libraryService.getMovies.and.returnValue(of({ movies: [{ name: 'X', year: 2000, tmdbId: 1 }] } as any));
    recommendationService.startScan.and.returnValue(of({ status: 'started', total: 1 } as any));

    component.scanLibrary(false);
    tick();

    expect(preferencesService.save).not.toHaveBeenCalled();
    expect(recommendationService.startScan).toHaveBeenCalled();
  }));

  it('onFreshScanCancel should dismiss the confirmation', () => {
    component.showFreshScanConfirm = true;
    component.onFreshScanCancel();
    expect(component.showFreshScanConfirm).toBeFalse();
  });

  it('searchFilter should filter groups by name or title', () => {
    component.allGaps = [
      gap({ id: 1, name: 'Alien', groupName: 'Alien Collection', owned: false }),
      gap({ id: 2, name: 'The Matrix', groupName: 'Matrix Collection', owned: false }),
    ];
    component.view = 'all';
    component.ignoredIds = new Set();

    component.searchFilter = 'alien';
    component.applyFilter();

    expect(component.filteredGroups.length).toBe(1);
    expect(component.filteredGroups[0].name).toBe('Alien Collection');
  });

  it('orders collections by their newest visible movie after rating and vote filters', () => {
    component.allGaps = [
      gap({ id: 1, groupName: 'Madea', year: '2025', tmdbRating: 5, tmdbVotes: 200 }),
      gap({ id: 2, groupName: 'Madea', year: '2024', tmdbRating: 7, tmdbVotes: 100 }),
      gap({ id: 3, groupName: 'Madea', year: '2006', tmdbRating: 7, tmdbVotes: 200 }),
      gap({ id: 4, groupName: 'Madea', year: '2009', tmdbRating: 7, tmdbVotes: 200 }),
      gap({ id: 5, groupName: 'Untold', year: 2021, tmdbRating: 7, tmdbVotes: 200 }),
      gap({ id: 6, groupName: 'Unknown', year: 'N/A' }),
    ];
    component.sortBy = 'year';
    component.minRating = 6;
    component.minVoteCount = 110;
    component.applyFilter();

    expect(component.filteredGroups.map(g => g.name)).toEqual(['Untold', 'Madea', 'Unknown']);
    expect(component.filteredGroups[1].gaps.map(g => g.year)).toEqual(['2009', '2006']);
    expect(component.ratingHiddenCount).toBe(2);
    expect(component.allGaps.map(g => g.id)).toEqual([1, 2, 3, 4, 5, 6]);
    component.renderLimit = 1;
    expect(component.visibleGroups[0].name).toBe('Untold');

    component.minRating = 0;
    component.minVoteCount = 0;
    component.applyFilter();
    expect(component.filteredGroups[0].name).toBe('Madea');
    expect(component.ratingHiddenCount).toBe(0);
  });

  it('orders collections by their newest search match', () => {
    component.allGaps = [
      gap({ id: 1, name: 'Hidden', groupName: 'A', year: 2025 }),
      gap({ id: 2, name: 'Match old', groupName: 'A', year: 2009 }),
      gap({ id: 3, name: 'Match new', groupName: 'B', year: 2021 }),
    ];
    component.sortBy = 'year';
    component.searchFilter = 'match';
    component.applyFilter();
    expect(component.filteredGroups.map(g => g.name)).toEqual(['B', 'A']);

    component.sortBy = 'default';
    component.applyFilter();
    expect(component.filteredGroups.map(g => g.name)).toEqual(['A', 'B']);
  });

  it('orders collections by their highest visible rating after vote filtering', () => {
    component.allGaps = [
      gap({ id: 1, groupName: 'A', year: 2000, tmdbRating: 9, tmdbVotes: 10 }),
      gap({ id: 2, groupName: 'A', year: 2000, tmdbRating: 6, tmdbVotes: 200 }),
      gap({ id: 3, groupName: 'B', year: 2000, tmdbRating: 8, tmdbVotes: 200 }),
    ];
    component.sortBy = 'rating';
    component.minVoteCount = 110;
    component.applyFilter();
    expect(component.filteredGroups.map(g => g.name)).toEqual(['B', 'A']);
  });

  it('exportResults should call exportService with filtered gaps', () => {
    component.filteredGroups = [{
      name: 'Coll',
      gaps: [gap({ id: 1, name: 'Movie', groupName: 'Coll', owned: false })],
    }];

    component.exportResults('csv');
    expect(exportService.exportGaps).toHaveBeenCalledWith(component.filteredGroups[0].gaps, 'csv');
  });

  it('should stop polling on destroy', () => {
    (component as any).pollSub = of(0).subscribe();
    component.ngOnDestroy();
    expect((component as any).pollSub).toBeNull();
  });

  it('does not replace the latest library selection with a late browse response', () => {
    const pending = new Subject<any>();
    component.selectedLibraries = ['Old'];
    libraryService.getMovies.and.returnValue(pending);
    component.loadItems();
    libraryService.getMovies.and.returnValue(of({ movies: [{ name: 'New', tmdbId: 2 }] } as any));
    component.selectedLibraries = ['New'];
    component.loadItems();
    pending.next({ movies: [{ name: 'Old', tmdbId: 1 }] });
    expect(component.items.map(item => item.name)).toEqual(['New']);
  });

  it('ignores a movie lookup completed after switching to TV', () => {
    const pending = new Subject<any>();
    recommendationService.getGapsForMovie.and.returnValue(pending);
    component.selectItem({ name: 'Old movie', tmdbId: 1 } as any);
    component.setMediaType('tv');
    pending.next([{ name: 'Old movie', tmdbId: 1 }]);
    expect(component.allGaps).toEqual([]);
    expect(component.loadingGaps).toBeFalse();
  });

  it('stops a pending scan start when its view is cleared', () => {
    const pending = new Subject<any>();
    recommendationService.startScan.and.returnValue(pending);
    component.selectedLibraries = ['Movies'];
    component.scanLibrary();
    component.clearResults();
    pending.next({});
    expect(recommendationService.getScanProgress).not.toHaveBeenCalled();
    expect(component.loadingGaps).toBeFalse();
  });

  it('filters ratings immediately, preserves raw results, and keeps notifications separate', () => {
    fixture.detectChanges();
    component.allGaps = [
      gap({ id: 1, name: 'Low rating', year: '2000', tmdbRating: 5.9, tmdbVotes: 200 }),
      gap({ id: 2, name: 'Few votes', year: '2000', tmdbRating: 8, tmdbVotes: 109 }),
      gap({ id: 3, name: 'At threshold', year: '2000', tmdbRating: 6, tmdbVotes: 110 }),
      gap({ id: 4, name: 'Owned', owned: true, tmdbRating: 2, tmdbVotes: 2 }),
      gap({ id: 5, name: 'Future', releaseDate: '2099-01-01', tmdbRating: 0, tmdbVotes: 0 }),
      gap({ id: 6, name: 'Unknown rating', year: '2000' }),
      gap({ id: 7, name: 'Unknown release', year: 'N/A', tmdbRating: 0, tmdbVotes: 0 }),
    ];
    component.minRating = 6;
    component.minVoteCount = 110;
    component.onRatingFilterChange();
    expect(component.filteredGroups.flatMap(g => g.gaps.map(x => x.id))).toEqual([3, 4, 5, 6, 7]);
    expect(component.ratingHiddenCount).toBe(2);
    expect(component.missingCount).toBe(4);
    expect(component.allGaps.length).toBe(7);
    expect(preferencesService.save).toHaveBeenCalledWith({ missingFilters: jasmine.objectContaining({ minRating: 6, minVoteCount: 110 }) });
    expect(recommendationService.startScan).not.toHaveBeenCalled();
    component.exportResults('csv');
    expect(exportService.exportGaps.calls.mostRecent().args[0].map(g => g.id)).toEqual([3, 4, 5, 6, 7]);
    component.clearRatingFilter();
    expect(component.filteredGroups.flatMap(g => g.gaps).length).toBe(7);
    expect(component.ratingHiddenCount).toBe(0);
  });

  it('keeps result filters and Show all reachable when every title is hidden', () => {
    fixture.detectChanges();
    component.hasServer = true;
    component.scanMode = true;
    component.allGaps = [gap({ id: 1, name: 'Hidden title', year: '2000', tmdbRating: 2, tmdbVotes: 10 })];
    component.minRating = 6;
    component.onRatingFilterChange();
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('1 title hidden');
    expect(fixture.nativeElement.querySelector('#recMinRating')).toBeTruthy();
    fixture.nativeElement.querySelector('.rating-filter-summary button').click();
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Hidden title');
    expect(component.ratingFilterActive).toBeFalse();
  });

  it('restores zero thresholds without re-enabling legacy limits, and ignores limits for TV', () => {
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES,
      qualityFilterEnabled: true, minRating: 6, minVoteCount: 110,
      missingFilters: { view: 'all', sortBy: 'default', genreFilter: null, showFuture: true, minRating: 0, minVoteCount: 0 },
    }));
    fixture.detectChanges();
    expect(component.minRating).toBe(0);
    expect(component.minVoteCount).toBe(0);
    component.mediaType = 'tv';
    component.minRating = 10;
    component.minVoteCount = 1000;
    component.allGaps = [gap({ id: 1, tmdbRating: 1, tmdbVotes: 1 })];
    component.applyFilter();
    expect(component.filteredGroups[0].gaps.length).toBe(1);
    expect(component.ratingHiddenCount).toBe(0);
  });

  it('keeps series options across pages and uses the selected provider for IDs', () => {
    component.mediaType = 'tv';
    component.tvProvider = 'tvdb';
    tvdbService.getShowGaps.and.returnValue(of({
      snapshotId: 'series', resultSize: 61, gaps: [], customLists: [], hasOfficialList: true,
    }));
    recommendationService.moviePage.and.returnValue(of({
      page: 1, genres: [], libraries: [], resultEntryCount: 61, missingCount: 61, ownedCount: 0,
      exclusionCount: 0, ratingHiddenCount: 0, seriesGroups: ['Family'], seriesYears: ['2000'],
      groups: [{ name: 'Family', eligible: true, total: 61, missing: 61, gaps: [
        { name: 'Show', tvdbId: 7, tmdbId: 9, year: '2000', franchiseName: 'Family' },
      ] }],
    } as any));
    component.selectItem({ name: 'Show', tvdbId: 3 } as any);
    expect(component.seriesGroups).toEqual(['Family']);
    expect(component.visibleGroups[0].gaps[0].id).toBe(7);
    component.seriesYear = '2000';
    component.applyFilter();
    expect(recommendationService.moviePage.calls.mostRecent().args[0]).toEqual(
      jasmine.objectContaining({ seriesYear: '2000', seriesProvider: 'tvdb', options: false }));
  });

  it('waits for three failed reads before offering a manual retry on the same page', fakeAsync(() => {
    const page = (n: number) => ({
      page: n, genres: [], libraries: [], resultEntryCount: 61, missingCount: 61, ownedCount: 0,
      exclusionCount: 0, ratingHiddenCount: 0, groups: [],
    } as any);
    let attempts = 0;
    const failure = defer(() => {
      attempts++;
      return throwError(() => ({ status: 503 }));
    });
    recommendationService.moviePage.and.returnValues(of(page(1)), failure, of(page(2)));
    component.resultView = 'cards';
    component.showImdbRatings = false;
    recommendationService.getGapsForMovie.and.returnValue(of({ snapshotId: 's', resultSize: 61, gaps: [] }));
    component.selectItem({ name: 'Movie', tmdbId: 3 } as any);
    component.loadMore();
    tick(500);
    component.loadMore();
    expect(attempts).toBe(2);
    expect(component.errorMessage).toBeFalsy();
    tick(1000);
    expect(component.errorMessage).toBeTruthy();
    tick(5000);
    expect(attempts).toBe(3);
    expect(component.hasMoreToRender).toBeTrue();
    component.loadMore();
    expect(component.errorMessage).toBe('');
    expect(component.hasMoreToRender).toBeFalse();
    const calls = recommendationService.moviePage.calls;
    expect(calls.count()).toBe(3);
    for (const index of [1, 2]) {
      expect(calls.argsFor(index)[0]).toEqual(jasmine.objectContaining({ page: 2 }));
    }
  }));

  it('discards late pages and keeps a split card stack together', () => {
    const late = new Subject<any>();
    const page = (n: number) => ({
      page: n, genres: [], libraries: [], resultEntryCount: 61, missingCount: 61, ownedCount: 0,
      exclusionCount: 0, ratingHiddenCount: 0,
      groups: [{ name: 'Saga', eligible: true, total: 61, missing: 61, gaps: [
        { name: 'Film', tmdbId: n, year: '2000', collectionName: 'Saga' },
      ] }],
    } as any);
    recommendationService.moviePage.and.returnValues(late, of(page(1)), of(page(2)));
    component.resultView = 'cards';
    component.showImdbRatings = false;
    recommendationService.getGapsForMovie.and.returnValue(of({ snapshotId: 's', resultSize: 61, gaps: [] }));
    component.selectItem({ name: 'Movie', tmdbId: 3 } as any);
    component.searchFilter = 'Film';
    component.applyFilter();
    late.next(page(99));
    component.loadMore();
    expect(component.visibleGroups.length).toBe(1);
    expect(component.visibleGroups[0].gaps.map(g => g.id)).toEqual([1, 2]);
    expect(component.hasMoreToRender).toBeFalse();
  });

  it('distinguishes actual zero ratings from missing metadata in API results', () => {
    recommendationService.getGapsForMovie.and.returnValue(of({ gaps: [
      { tmdbId: 1, name: 'Unrated', year: '2000', voteAverage: 0, voteCount: 0 },
      { tmdbId: 2, name: 'Unknown', year: '2000' },
    ] } as any));
    component.minRating = 6;
    component.minVoteCount = 110;
    component.selectItem({ name: 'Movie', year: 2000, posterUrl: null, tmdbId: 3 });
    expect(component.filteredGroups.flatMap(g => g.gaps.map(x => x.id))).toEqual([2]);
    expect(component.ratingHiddenCount).toBe(1);
    component.clearRatingFilter();
    expect(component.filteredGroups.flatMap(g => g.gaps).length).toBe(2);
  });

  it('reports polling failures instead of leaving a permanent spinner', fakeAsync(() => {
    recommendationService.getScanProgress.and.returnValue(throwError(() => new Error('offline')));
    component.loadingGaps = true;
    (component as any).startPolling(['Movies']);
    tick();
    expect(component.loadingGaps).toBeFalse();
    expect(component.errorMessage).toContain('Lost connection');
  }));

  it('does not restore a different servers scan for an identically named library', () => {
    component.activeServerName = 'Old server';
    (component as any).cacheCompletedScan(['Movies'], [gap({ id: 1, name: 'Old result' })], 1);
    component.activeServerName = 'New server';
    component.selectedLibraries = ['Movies'];
    libraryService.getMovies.and.returnValue(of({ movies: [] }));
    component.loadItems();
    expect(component.allGaps).toEqual([]);
    expect(component.scanMode).toBeFalse();
  });

  it('does not apply a remembered movie genre when opening TV', fakeAsync(() => {
    component.mediaType = 'tv';
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES, missingFilters: {
      view: 'all', sortBy: 'default', genreFilter: 18, showFuture: true,
    } }));
    fixture.detectChanges();
    tick();
    expect(component.genreFilter).toBeNull();
  }));

  it('links saved TV titles without slugs to their TVDB ID', () => {
    component.mediaType = 'tv';
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [{ tvdbId: 123, name: 'TV title' }], hasOfficialList: true, customLists: [] } as any));
    component.selectItem({ tvdbId: 123, name: 'TV title' } as any);
    expect(component.allGaps[0].externalUrl).toBe('https://thetvdb.com/dereferrer/series/123');
  });

  it('formats TMDB recommendation groups through translations', () => {
    component.mediaType = 'tv';
    component.tvProvider = 'tmdb';
    const i18n = TestBed.inject(I18nService);

    const raw = [{
      tmdbId: 10, name: 'Related', year: 2020, recommendationSource: 'Owned', owned: false,
    }];

    expect((component as any).normalizeGaps(raw)[0].groupName).toBe('Recommended from Owned');

    i18n.use('fr');
    expect((component as any).normalizeGaps(raw)[0].groupName).toBe('Recommandé à partir de Owned');
    i18n.use('en');
  });

  it('offers custom lists and checks the selected list using the current library context', () => {
    component.mediaType = 'tv';
    component.selectedLibraries = ['Anime', 'TV'];
    component.activeSource = 'jellyfin';
    const lists = [{ id: 17543, name: 'Digimon', url: 'https://thetvdb.com/lists/17543' }];
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [], hasOfficialList: false, customLists: lists }));
    component.selectItem({ tvdbId: 72241, name: 'Digimon', year: 1999, posterUrl: null });
    expect(component.customTvLists).toEqual(lists);
    expect(component.selectedTvListId).toBeNull();
    expect(tvdbService.getShowGaps).toHaveBeenCalledWith(72241, ['Anime', 'TV'], true, 'jellyfin', null);
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [{ tvdbId: 2, name: 'Digimon Tamers', franchiseName: 'Digimon', owned: false }], hasOfficialList: false, customLists: lists } as any));
    component.selectCustomTvList(17543);
    expect(tvdbService.getShowGaps).toHaveBeenCalledWith(72241, ['Anime', 'TV'], true, 'jellyfin', 17543);
    expect(component.allGaps[0].name).toBe('Digimon Tamers');
    expect(component.selectedTvList?.url).toBe(lists[0].url);
    component.selectCustomTvList(null);
    expect(component.allGaps).toEqual([]);
    expect(component.loadingGaps).toBeFalse();
  });

  it('cancels custom-list lookups and clears the selection when switching shows or media', () => {
    component.mediaType = 'tv';
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [], hasOfficialList: false, customLists: [{ id: 1, name: 'Custom', url: '' }] }));
    component.selectItem({ tvdbId: 1, name: 'First', year: 2000, posterUrl: null });
    const pending = new Subject<any>();
    tvdbService.getShowGaps.and.returnValue(pending);
    component.selectCustomTvList(1);
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [], hasOfficialList: true, customLists: [] }));
    component.selectItem({ tvdbId: 2, name: 'Second', year: 2001, posterUrl: null });
    pending.next({ gaps: [{ tvdbId: 99 }], hasOfficialList: false, customLists: [{ id: 1 }] });
    expect(component.allGaps).toEqual([]);
    expect(component.customTvLists).toEqual([]);
    expect(component.selectedTvListId).toBeNull();
    expect(component.hasOfficialTvList).toBeTrue();
    component.setMediaType('movie');
    expect(component.hasOfficialTvList).toBeNull();
  });

  it('keeps the custom-list selector available after a lookup failure', () => {
    component.mediaType = 'tv';
    const lists = [{ id: 1, name: 'Custom', url: '' }];
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [], hasOfficialList: false, customLists: lists }));
    component.selectItem({ tvdbId: 1, name: 'Show', year: 2000, posterUrl: null });
    tvdbService.getShowGaps.and.returnValue(throwError(() => ({ error: { error: 'Could not load the selected custom list from TheTVDB' } })));
    component.selectCustomTvList(1);
    expect(component.customTvLists).toEqual(lists);
    expect(component.loadingGaps).toBeFalse();
    expect(component.errorMessage).toContain('Could not load the selected custom list');
  });

  it('renders custom choices before there are any gaps and handles dropdown selection', () => {
    fixture.detectChanges();
    component.loading = false;
    component.hasServer = true;
    component.mediaType = 'tv';
    const lists = [{ id: 17543, name: 'Digimon', url: 'https://thetvdb.com/lists/17543' }];
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [], hasOfficialList: false, customLists: lists }));
    component.selectItem({ tvdbId: 72241, name: 'Digimon', year: 1999, posterUrl: null });
    fixture.detectChanges();
    const select: HTMLSelectElement = fixture.nativeElement.querySelector('#custom-tv-list');
    expect(select).toBeTruthy();
    expect(select.options.length).toBe(2);
    expect(select.options[1].text).toContain('Digimon (#17543)');
    select.value = select.options[1].value;
    select.dispatchEvent(new Event('change'));
    fixture.detectChanges();
    expect(tvdbService.getShowGaps).toHaveBeenCalledWith(72241, [], true, 'plex', 17543);
    const link: HTMLAnchorElement = fixture.nativeElement.querySelector('a[href="https://thetvdb.com/lists/17543"]');
    expect(link.target).toBe('_blank');
    expect(fixture.nativeElement.textContent).toContain('no additional TV shows');
  });

  it('distinguishes no custom lists from an official franchise with no gaps', () => {
    fixture.detectChanges();
    component.loading = false;
    component.hasServer = true;
    component.mediaType = 'tv';
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [], hasOfficialList: false, customLists: [] }));
    component.selectItem({ tvdbId: 1, name: 'Show', year: 2000, posterUrl: null });
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('#custom-tv-list')).toBeNull();
    expect(fixture.nativeElement.textContent).toContain('No custom lists are available');
    tvdbService.getShowGaps.and.returnValue(of({ gaps: [], hasOfficialList: true, customLists: [] }));
    component.selectItem({ tvdbId: 2, name: 'Official', year: 2000, posterUrl: null });
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('#custom-tv-list')).toBeNull();
    expect(fixture.nativeElement.textContent).not.toContain('No custom lists are available');
    expect(fixture.nativeElement.textContent).toContain('franchise is complete');
  });

  it('restores visible results when an ignore request fails', () => {
    const pending = new Subject<any>();
    recommendationService.addIgnored.and.returnValue(pending);
    const movie = gap({ id: 123, name: 'Movie', groupName: 'Collection' });
    component.allGaps = [movie];
    component.pendingIgnoreGap = movie;
    component.onIgnoreConfirm();
    expect(component.filteredGroups).toEqual([]);
    pending.error(new Error('offline'));
    expect(component.ignoredIds.has(123)).toBeFalse();
    expect(component.filteredGroups[0].gaps[0].id).toBe(123);
    expect(component.errorMessage).toContain('ignore');
  });

  it('does not apply a failed movie unignore to the TV ignore list', () => {
    const pending = new Subject<any>();
    recommendationService.removeIgnored.and.returnValue(pending);
    component.ignoredIds.add(123);
    component.toggleIgnore(gap({ id: 123 }), new Event('click'));
    component.setMediaType('tv');
    pending.error(new Error('offline'));
    expect(component.ignoredIds.has(123)).toBeFalse();
  });

  it('sends the result library context to Radarr for automatic routing', () => {
    radarrService.getConfig.and.returnValue(of({ enabled: true } as any));
    radarrService.getLibraryTmdbIds.and.returnValue(of({ tmdb_ids: [] }));
    radarrService.addMovie.and.returnValue(of({ message: 'Added' }));
    component.refreshDownloaderStatus('radarr');
    component.activeSource = 'plex';
    component.activeServerName = 'Plex';
    component.downloaderLibraries = ['Movies'];
    component.selectedLibraries = ['Other'];
    component.sendToDownloader(gap({ id: 123, name: 'Test', year: 2020, radarrEligible: true }), new Event('click'));
    expect(radarrService.addMovie).toHaveBeenCalledWith(123, 'Test', 2020, {
      source: 'plex', server: 'Plex', library_names: ['Movies'],
    });
  });

  it('dismisses a movie ignore confirmation when switching to TV', () => {
    component.pendingIgnoreGap = gap({ id: 123 });
    component.setMediaType('tv');
    expect(component.pendingIgnoreGap).toBeNull();
    component.onIgnoreConfirm();
    expect(tvdbService.addIgnored).not.toHaveBeenCalled();
  });

  it('sends TV library context to Sonarr for automatic routing', () => {
    component.setMediaType('tv');
    component.activeSource = 'plex';
    component.activeServerName = 'Plex';
    component.downloaderLibraries = ['TV'];
    sonarrService.getConfig.and.returnValue(of({ enabled: true } as any));
    sonarrService.getLibraryTvdbIds.and.returnValue(of({ tvdb_ids: [] }));
    sonarrService.addSeries.and.returnValue(of({ message: 'Added' }));
    component.refreshDownloaderStatus('sonarr');
    component.sendToDownloader(gap({ id: 123, name: 'Test show', sonarrEligible: true }), new Event('click'));
    expect(sonarrService.addSeries).toHaveBeenCalledWith(123, 'Test show', {
      source: 'plex', server: 'Plex', library_names: ['TV'],
    });
    expect(radarrService.addMovie).not.toHaveBeenCalled();
    component.setMediaType('movie');
    expect(component.downloaderLibraries).toEqual([]);
  });

  it('matches Sonarr status using the active TV provider ID', () => {
    component.mediaType = 'tv';
    component.tvProvider = 'tmdb';
    sonarrService.getConfig.and.returnValue(of({ enabled: true } as any));
    sonarrService.getLibraryTvdbIds.and.returnValue(of({ tvdb_ids: [200], tmdb_ids: [100] }));

    component.refreshDownloaderStatus('sonarr');

    expect(component.downloaderStatusOf(100)).toBe('sent');
    expect(component.downloaderStatusOf(200)).toBeUndefined();
    component.tvProvider = 'tvdb';
    expect(component.downloaderStatusOf(100)).toBeUndefined();
    expect(component.downloaderStatusOf(200)).toBe('sent');
  });
  function dashboardLink(type: 'movie' | 'tv'): void {
    const router = TestBed.inject(Router);
    const url = router.parseUrl(`/recommended?latest=1&type=${type}`);
    spyOn(router, 'parseUrl').and.returnValue(url);
    activeServerService.getActive.and.returnValue(of(activeServer('plex', 'Plex', [
      { title: 'Movies', type: 'movie' }, { title: 'Shows', type: 'show' },
    ])));
  }

  it('handles the first TV click when the initial navigation already ended', () => {
    const router = TestBed.inject(Router);
    const events = new Subject<NavigationEnd>();
    let url = '/recommended';
    spyOnProperty(router, 'events').and.returnValue(events);
    spyOnProperty(router, 'url').and.callFake(() => url);
    fixture.detectChanges();
    url = '/recommended?type=tv';
    events.next(new NavigationEnd(2, url, url));
    expect(component.mediaType).toBe('tv');
  });

  it('loads the configured ignored list and completed results once when switching tabs', () => {
    const router = TestBed.inject(Router);
    const events = new Subject<NavigationEnd>();
    let url = '/recommended';
    spyOnProperty(router, 'events').and.returnValue(events);
    spyOnProperty(router, 'url').and.callFake(() => url);
    activeServerService.getActive.and.returnValue(of(activeServer('plex', 'Plex', [
      { title: 'Movies', type: 'movie' }, { title: 'Shows', type: 'show' },
    ])));
    fixture.detectChanges();
    events.next(new NavigationEnd(1, url, url));

    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES, tvMetadataProvider: 'tmdb' }));
    url = '/recommended?type=tv';
    events.next(new NavigationEnd(2, url, url));

    expect(component.mediaType).toBe('tv');
    expect(tvdbService.getIgnored).toHaveBeenCalledOnceWith('tmdb');
    expect(tvdbService.getScanProgress).toHaveBeenCalledOnceWith('tmdb', true);
  });

  it('opens the latest TV scan from the dashboard in the Missing filter', () => {
    dashboardLink('tv');
    tvdbService.getScanProgress.and.returnValue(of({
      status: 'done', phase: 'titles', processed: 10, total: 10, current_show: '', franchises_found: 1,
      gaps: [{ tvdbId: 42, name: 'Missing Show', year: 2025, posterUrl: null, overview: '', slug: '', franchiseName: 'Series', owned: false }],
      total_owned: 10, libraries: ['Shows'], completed_at: '2026-09-24T00:00:00Z', error: null,
    }));
    fixture.detectChanges();
    expect(component.mediaType).toBe('tv');
    expect(component.view).toBe('missing');
    expect(component.allGaps[0].name).toBe('Missing Show');
    expect(component.selectedLibraries).toEqual(['Shows']);
    expect(component.downloaderLibraries).toEqual([]);
    expect(recommendationService.getScanProgress).not.toHaveBeenCalled();
  });

  it('shows a partial TMDB TV scan and its warning together', () => {
    dashboardLink('tv');
    preferencesService.load.and.returnValue(of({ ...DEFAULT_PREFERENCES, tvMetadataProvider: 'tmdb' }));
    tvdbService.getConfig.and.returnValue(of({ enabled: true, api_key: '', pin: '', language: 'eng' }));
    const warning = 'Scan completed with warnings. 1 show unchecked.';
    tvdbService.getScanProgress.and.returnValue(of({
      status: 'done', phase: 'shows', processed: 2, total: 2, current_show: '', franchises_found: 1,
      gaps: [{
        tmdbId: 42, name: 'Verified missing show', year: 2020, posterUrl: null, overview: '',
        franchiseName: '', recommendationSource: 'Owned show', owned: false,
      }],
      total_owned: 2, libraries: ['Shows'], completed_at: '2026-09-24T00:00:00Z',
      error: null, scan_warning: warning,
    }));
    fixture.detectChanges();
    expect(tvdbService.getScanProgress).toHaveBeenCalledWith('tmdb', false);
    expect(component.tvProvider).toBe('tmdb');
    expect(component.allGaps[0].name).toBe('Verified missing show');
    expect(fixture.nativeElement.querySelector('.alert-warning[role="status"]')?.textContent).toContain(warning);
  });

  it('restores verified TheTVDB results with the warning from a partial scan', () => {
    dashboardLink('tv');
    tvdbService.getConfig.and.returnValue(of({ enabled: true, api_key: '', pin: '', language: 'eng' }));
    const warning = 'Scan completed with warnings. 1 show unchecked.';
    tvdbService.getScanProgress.and.returnValue(of({
      status: 'done', phase: 'titles', processed: 1, total: 1, current_show: '', franchises_found: 1,
      gaps: [{
        tvdbId: 42, name: 'Verified missing show', year: 2020, posterUrl: null, overview: '',
        franchiseName: 'Verified franchise', owned: false,
      }],
      total_owned: 2, libraries: ['Shows'], completed_at: '2026-09-24T00:00:00Z',
      error: null, scan_warning: warning,
    }));
    fixture.detectChanges();
    expect(tvdbService.getScanProgress).toHaveBeenCalledWith('tvdb', false);
    expect(component.allGaps[0].name).toBe('Verified missing show');
    expect(fixture.nativeElement.querySelector('.alert-warning[role="status"]')?.textContent).toContain(warning);
  });

  it('replaces stale cached results with an empty completed dashboard scan', () => {
    dashboardLink('movie');
    recommendationService.getScanProgress.and.returnValue(of({
      status: 'done', processed: 10, total: 10, current_movie: '', collections_found: 0,
      gaps: [], total_owned: 10, libraries: ['Movies'], completed_at: '2026-09-24T00:00:00Z', error: null,
    }));
    component.allGaps = [gap({ id: 1, name: 'Old results' })];
    component.activeServerName = 'Plex';
    (component as any).cacheCompletedScan(['Movies'], component.allGaps, 1);
    (component as any).captureSavedScanParam();
    (component as any).loadContext(false);
    expect(component.allGaps).toEqual([]);
    expect(component.scanMode).toBeTrue();
    expect(component.totalOwned).toBe(10);
    expect(component.loadingGaps).toBeFalse();
    expect(recommendationService.cancelScan).not.toHaveBeenCalled();
    libraryService.getMovies.and.returnValue(of({ movies: [] }));
    component.loadItems();
    expect(component.allGaps).toEqual([]);
  });

  it('shows the warning for an empty partial movie scan without claiming there are no gaps', () => {
    dashboardLink('movie');
    const warning = 'Scan completed with warnings. 1 movie unchecked.';
    recommendationService.getScanProgress.and.returnValue(of({
      status: 'done', processed: 2, total: 2, current_movie: '', collections_found: 0,
      gaps: [], total_owned: 2, libraries: ['Movies'], completed_at: '2026-09-24T00:00:00Z',
      error: null, scan_warning: warning,
    }));
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.alert-warning')?.textContent).toContain(warning);
    expect(fixture.nativeElement.textContent).not.toContain('No gaps found for the selected libraries');
  });

  it('reloads completed results on the active provider without scan mutations', () => {
    fixture.detectChanges();
    recommendationService.getScanProgress.calls.reset();
    component.refreshResults();
    expect(recommendationService.getScanProgress).toHaveBeenCalledOnceWith(true);
    expect(component.refreshing).toBeFalse();
    component.mediaType = 'tv';
    for (const provider of ['tmdb', 'tvdb'] as const) {
      component.tvProvider = provider;
      tvdbService.getScanProgress.calls.reset();
      component.refreshResults();
      expect(tvdbService.getScanProgress).toHaveBeenCalledOnceWith(provider, true);
    }
    expect(recommendationService.startScan).not.toHaveBeenCalled();
    expect(tvdbService.startScan).not.toHaveBeenCalled();
  });

  it('allows refresh after a failure and discards a pending read when switching to TV', () => {
    fixture.detectChanges();
    const pending = new Subject<never>();
    recommendationService.getScanProgress.calls.reset();
    recommendationService.getScanProgress.and.returnValues(throwError(() => new Error('offline')), pending);
    component.refreshResults();
    expect(component.errorMessage).toContain('Could not load the latest scan');
    expect(component.refreshing).toBeFalse();
    component.refreshResults();
    component.refreshResults();
    expect(recommendationService.getScanProgress).toHaveBeenCalledTimes(2);
    expect(component.refreshing).toBeTrue();
    expect(pending.observed).toBeTrue();
    component.setMediaType('tv', false);
    expect(pending.observed).toBeFalse();
    expect(component.refreshing).toBeFalse();
    expect(component.errorMessage).toBe('');
    expect(recommendationService.startScan).not.toHaveBeenCalled();
  });

  it('keeps polling after a stop request until the worker confirms it', fakeAsync(() => {
    dashboardLink('movie');
    const scanning = {
      status: 'scanning' as const, processed: 1, total: 3, current_movie: 'A', collections_found: 1,
      gaps: [], total_owned: 3, libraries: ['Movies'], completed_at: null, error: null,
    };
    recommendationService.getScanProgress.and.returnValue(of(scanning));
    recommendationService.cancelScan.and.returnValue(of({ cancelled: true }));
    fixture.detectChanges();
    tick();
    component.stopScan();
    component.stopScan();
    expect(component.stopping).toBeTrue();
    expect(recommendationService.cancelScan).toHaveBeenCalledTimes(1);
    recommendationService.getScanProgress.and.returnValue(of({ ...scanning, status: 'cancelled' }));
    tick(1000);
    expect(component.stopping).toBeFalse();
    expect(component.loadingGaps).toBeFalse();
    fixture.destroy();
  }));

  it('attaches to a running dashboard scan without starting or cancelling another', fakeAsync(() => {
    dashboardLink('movie');
    recommendationService.getScanProgress.and.returnValue(of({
      status: 'scanning', processed: 5, total: 10, current_movie: 'Movie', collections_found: 1,
      gaps: [], total_owned: 10, libraries: ['Movies'], completed_at: null, error: null,
    }));
    fixture.detectChanges();
    tick();
    expect(component.loadingGaps).toBeTrue();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('50');
    expect(recommendationService.startScan).not.toHaveBeenCalled();
    expect(recommendationService.cancelScan).not.toHaveBeenCalled();
    fixture.destroy();
  }));

  it('shows a useful message when the dashboard scan cannot be loaded', () => {
    dashboardLink('tv');
    tvdbService.getScanProgress.and.returnValue(throwError(() => new Error('offline')));
    fixture.detectChanges();
    expect(component.loadingGaps).toBeFalse();
    expect(component.errorMessage).toContain('Could not load the latest scan');
  });

});
