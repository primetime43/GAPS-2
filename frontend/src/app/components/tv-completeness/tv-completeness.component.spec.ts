import { ExportService } from '../../services/export.service';
import { ComponentFixture, fakeAsync, TestBed, tick } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { of, Subject, throwError } from 'rxjs';
import { ActiveServerService } from '../../services/active-server.service';
import { CompletenessStatus, TvCompletenessService } from '../../services/tv-completeness.service';
import { TvCompletenessComponent } from './tv-completeness.component';

describe('TV completeness', () => {
  const includeSpecialsKey = 'gaps-tv-completeness-include-specials';
  const status: CompletenessStatus = {
    scanning: false, error: null, exclusions: [],
    result: {
      incompleteCount: 2, checkedCount: 3, uncheckedCount: 1,
      libraries: ['TV', 'Archive'], completedAt: '2026-01-01T00:00:00Z', includesOwnedEpisodes: true,
      shows: [
        {
          tmdbId: 1, name: 'First Show', library: 'TV', year: 2020, posterUrl: '/first-poster.jpg',
          missingEpisodeCount: 1, affectedSeasonCount: 1,
          seasons: [
            { number: 0, wholeSeason: false, missingCount: 0, episodes: [
              { number: 1, name: 'Bonus Episode', airDate: '2018-01-01', owned: true },
            ] },
            { number: 1, wholeSeason: false, missingCount: 0, episodes: [
              { number: 1, name: 'Owned Premiere', airDate: '2019-01-01', owned: true },
            ] },
            { number: 2, wholeSeason: false, missingCount: 1, episodes: [
              { number: 1, name: 'Owned Return', airDate: '2020-01-01', owned: true },
              { number: 3, name: 'Aired Episode', airDate: '2020-01-01', owned: false },
            ] },
          ],
        },
        { tmdbId: 2, name: 'Second Show', library: 'Archive', year: 2021, seasons: [],
          missingEpisodeCount: 1, affectedSeasonCount: 1 },
      ],
    },
  };
  let service: jasmine.SpyObj<TvCompletenessService>;

  beforeEach(() => {
    localStorage.removeItem(includeSpecialsKey);
    service = jasmine.createSpyObj('TvCompletenessService', ['status', 'summary', 'scan', 'cancel', 'setExclusion', 'details', 'seasonBatch']);
    service.status.and.returnValue(of(status));
    TestBed.configureTestingModule({
      imports: [TvCompletenessComponent],
      providers: [
        provideRouter([]),
        { provide: TvCompletenessService, useValue: service },
        { provide: ActiveServerService, useValue: { getActive: () => of({
          source: 'jellyfin', server: 'Test', libraries: [{ title: 'TV', type: 'tvshows' }],
        }) } },
      ],
    });
  });

  it('stops only the observed run, waits for confirmation and reloads without starting', fakeAsync(() => {
    const active = { ...status, runId: 'live', scanning: true, manual: true, result: null };
    service.status.and.returnValues(of(active), of({ ...active, cancelling: true }),
      of({ ...status, cancelledRunId: 'live' }), of(status));
    service.cancel.and.returnValue(of({ cancelled: true }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.componentInstance.stopScan();
    fixture.componentInstance.stopScan();
    expect(service.cancel).toHaveBeenCalledOnceWith('jellyfin', 'live');
    tick(2000);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.btn-outline-danger').disabled).toBeTrue();
    expect(fixture.nativeElement.querySelector('.refresh')).toBeNull();
    tick(2000);
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Scan stopped');
    fixture.nativeElement.querySelector('.refresh').click();
    tick();
    expect(service.status).toHaveBeenCalledTimes(4);
    expect(service.scan).not.toHaveBeenCalled();
    fixture.destroy();
  }));

  it('follows the active libraries and never retries a stale stop on the next run', fakeAsync(() => {
    const active = { ...status, runId: 'old', scanning: true, manual: true, result: null };
    service.status.and.returnValues(of({ ...active, activeLibraries: ['TV'] }),
      of({ ...active, runId: 'next', activeLibraries: ['Archive'] }), of(status));
    service.cancel.and.returnValue(throwError(() => ({ status: 409 })));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.detectChanges();
    const tv = fixture.nativeElement.querySelector('#episode-scan-lib-TV');
    expect(tv.checked).toBeTrue();
    fixture.componentInstance.stopScan();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.btn-outline-danger').disabled).toBeTrue();
    tick(2000);
    fixture.detectChanges();
    expect(tv.checked).toBeFalse();
    expect(fixture.nativeElement.querySelector('.btn-outline-danger').disabled).toBeFalse();
    tick(2000);
    expect(service.cancel).toHaveBeenCalledOnceWith('jellyfin', 'old');
    expect(fixture.componentInstance.scanning).toBeFalse();
    fixture.destroy();
  }));

  it('keeps the existing page on return unless a new scan is available', fakeAsync(() => {
    service.summary.and.returnValues(of({ scanning: false, completedAt: status.result!.completedAt }),
      of({ scanning: false, completedAt: 'new' }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.componentInstance.checkForUpdates();
    tick();
    expect(service.status).toHaveBeenCalledTimes(1);
    fixture.componentInstance.checkForUpdates();
    tick();
    expect(service.status).toHaveBeenCalledTimes(2);
    expect(service.scan).not.toHaveBeenCalled();
    fixture.destroy();
  }));

  it('allows another stop after a network error without losing progress', fakeAsync(() => {
    service.status.and.returnValue(of({ ...status, scanning: true, runId: 'one' }));
    service.cancel.and.returnValue(throwError(() => ({ status: 503 })));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.componentInstance.stopScan();
    expect(fixture.componentInstance.error).toContain('Could not cancel');
    tick(2000);
    expect(fixture.componentInstance.scanning).toBeTrue();
    fixture.componentInstance.stopScan();
    expect(service.cancel).toHaveBeenCalledTimes(2);
    fixture.destroy();
  }));

  it('batches expansion and cancels outstanding batches when collapsed', () => {
    const component = TestBed.createComponent(TvCompletenessComponent).componentInstance;
    component.server = { source: 'jellyfin', server: 'Test' } as any;
    const rows = Array.from({ length: 50 }, (_, i) => ({
      ...status.result!.shows[0], position: i + 1, tmdbId: i + 1, seasons: [],
    }));
    const first = new Subject<any>();
    service.seasonBatch.and.returnValue(first);
    component.togglePageShows(rows);
    expect(service.seasonBatch.calls.count()).toBe(1);
    expect(service.seasonBatch.calls.first().args[1]['details']).toBe('1,2,3,4,5,6,7,8,9,10');
    component.togglePageShows(rows);
    first.next({ details: { '1': status.result!.shows[0].seasons } });
    first.complete();
    expect(rows[0].seasons.length).toBe(0);
    expect(service.seasonBatch.calls.count()).toBe(1);
    const details = Object.fromEntries(rows.map(row => [row.position, status.result!.shows[0].seasons]));
    service.seasonBatch.and.returnValue(of({ details }));
    component.togglePageShows(rows);
    expect(service.seasonBatch.calls.count()).toBe(6);
    expect(rows[49].seasons.length).toBe(3);
    expect(service.details).not.toHaveBeenCalled();
  });

  it('uses inline detail when expanding twice and keeps the top pager stationary', fakeAsync(() => {
    const row = { ...status.result!.shows[0], position: 1 };
    const window = {
      snapshotId: 'generation', shows: [row], years: [2020], excludedYears: [],
      exclusionCount: 0, exclusionLibraries: [], issueCount: 0,
      counts: { missing: 1, owned: 1, all: 2 }, total: 70, page: 1,
    };
    service.status.and.returnValue(of({ ...status, window }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    const key = row.tmdbId + '/' + row.library;
    for (let i = 0; i < 2; i++) {
      component.toggleShow(key);
      component.toggleSeason(key, row.seasons[2].number);
      component.toggleShow(key);
    }
    expect(service.details).not.toHaveBeenCalled();
    const scroll = spyOn(HTMLElement.prototype, 'scrollIntoView');
    component.goToPage(2);
    expect(scroll).not.toHaveBeenCalled();
    component.sortColumn('name');
    expect(component.options.descending).toBeFalse();
    component.sortColumn('name');
    expect(component.options.descending).toBeTrue();
    fixture.destroy();
  }));

  it('reads a page and loads only expanded episode details', fakeAsync(() => {
    const row = { ...status.result!.shows[0], position: 1, seasons: [] as any[] };
    const window = {
      snapshotId: 'generation', shows: [row], years: [2020], excludedYears: [],
      exclusionCount: 0, exclusionLibraries: [], issueCount: 0,
      counts: { missing: 90, owned: 100, all: 190 }, total: 70, page: 1,
    };
    service.status.and.returnValue(of({ ...status, window }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    expect(component.visibleCount).toBe(70);
    expect(component.episodeCounts.missing).toBe(90);
    expect(service.details).not.toHaveBeenCalled();
    const season = status.result!.shows[0].seasons[2];
    service.details.and.returnValues(
      of({ seasons: [{ ...season, episodes: [], visible: 1, total: 2 }], episodes: [], details: [] }),
      of({ seasons: [], episodes: [season.episodes[1]], details: [] }));
    const key = row.tmdbId + '/' + row.library;
    component.toggleShow(key);
    expect(component.seasonRows(row)[0].count).toBe(1);
    component.toggleSeason(key, season.number);
    expect(row.seasons[0].episodes[0].name).toBe('Aired Episode');
    component.toggleShow(key);
    expect(row.seasons.length).toBe(0);
    component.page = 2;
    expect(service.status.calls.mostRecent().args[1]?.['page']).toBe(2);
    fixture.destroy();
  }));

  it('keeps an expired page retry cancellable and clears a failed read after recovery', fakeAsync(() => {
    const window = {
      snapshotId: 'old', shows: [], years: [], excludedYears: [], exclusionCount: 0,
      exclusionLibraries: [], issueCount: 0, counts: { missing: 0, owned: 0, all: 0 }, total: 0, page: 1,
    };
    const retry = new Subject<CompletenessStatus>();
    service.status.and.returnValues(of({ ...status, window }), throwError(() => ({ status: 409 })),
      retry, throwError(() => ({ status: 503 })), of({ ...status, window }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const c = fixture.componentInstance;
    c.page = 2;
    expect(retry.observed).toBeTrue();
    c.loadMoreCards();
    expect(service.status).toHaveBeenCalledTimes(3);
    c.page = 1;
    expect(retry.observed).toBeFalse();
    expect(c.error).toBeTruthy();
    c.page = 1;
    expect(c.error).toBe('');
    fixture.destroy();
  }));

  it('clamps the server page, retries an expired snapshot and discards a late filter', fakeAsync(() => {
    const window = {
      snapshotId: 'old', shows: [], years: [], excludedYears: [], exclusionCount: 0,
      exclusionLibraries: [], issueCount: 0, counts: { missing: 0, owned: 0, all: 0 }, total: 0, page: 1,
    };
    const late = new Subject<CompletenessStatus>();
    service.status.and.returnValues(of({ ...status, window }), late, throwError(() => ({ status: 409 })),
      of({ ...status, window: { ...window, snapshotId: 'new' } }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    component.query = 'first';
    component.page = 1;
    component.query = 'second';
    component.page = 3;
    late.next({ ...status, window });
    expect(component.page).toBe(1);
    expect(component.status?.window?.snapshotId).toBe('new');
    expect(service.status.calls.mostRecent().args[1]?.['snapshotId']).toBeUndefined();
    fixture.destroy();
  }));

  it('keeps both directions of each table sort free of lost or duplicate rows', () => {
    const component = TestBed.createComponent(TvCompletenessComponent).componentInstance;
    component.status = status;
    for (const key of ['name', 'library', 'episodes', 'seasons'] as const) {
      component.options.sort = key;
      component.options.descending = false;
      const ascending = component.visibleShows.map(show => show.name);
      component.options.descending = true;
      const descending = component.visibleShows.map(show => show.name);
      expect(ascending.length).toBe(2);
      expect([...descending].sort()).toEqual([...ascending].sort());
      if (key === 'name') expect(descending).toEqual([...ascending].reverse());
    }
  });

  it('sorts series globally and exports the filtered episodes even when collapsed', async () => {
    const component = TestBed.createComponent(TvCompletenessComponent).componentInstance;
    component.status = status;
    component.options.sort = 'year';
    component.options.descending = true;
    expect(component.visibleShows.map(show => show.year)).toEqual([2021, 2020]);
    component.options.year = '2020';
    const write = spyOn(TestBed.inject(ExportService), 'exportRows').and.resolveTo();
    await component.exportResults('csv');
    expect(write.calls.mostRecent().args[0]).toEqual([
      jasmine.objectContaining({ Show: 'First Show', Episode: 'S02E03', Status: 'Missing' }),
    ]);
    component.resetFilters();
    expect(component.visibleShows.length).toBe(2);
  });

  it('expands only the current page and retains the poster in card mode', fakeAsync(() => {
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    const component = fixture.componentInstance;
    fixture.detectChanges();
    tick();
    const first = component.visibleShows.slice(0, 1);
    component.togglePageShows(first);
    expect(component.expansion.size).toBe(1);
    component.display = 'cards';
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.episode-cards .show-open .show-poster, .episode-cards .show-open .show-poster-placeholder')).toBeTruthy();
    component.togglePageShows(first);
    expect(component.expansion.size).toBe(0);
  }));

  function confirmExclusion(fixture: ComponentFixture<TvCompletenessComponent>): void {
    fixture.detectChanges();
    const dialog = fixture.nativeElement.querySelector('dialog[open]') as HTMLDialogElement;
    expect(dialog.textContent).toContain(fixture.componentInstance.pendingAction!.message);
    dialog.querySelector<HTMLButtonElement>('.btn-confirm')!.click();
    fixture.detectChanges();
  }

  it('allows cancelling by default and respects the explicit opt-out', fakeAsync(() => {
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    const show = status.result!.shows[0];
    component.exclude(show, 2, 3);
    fixture.detectChanges();
    const dialog = fixture.nativeElement.querySelector('dialog[open]') as HTMLDialogElement;
    expect(dialog.textContent).toContain('S02E03');
    dialog.querySelector<HTMLButtonElement>('[autofocus]')!.click();
    expect(dialog.open).toBeFalse();
    expect(service.setExclusion).not.toHaveBeenCalled();
    const key = 'gaps-confirm-exclusions.episodes';
    const previous = localStorage.getItem(key);
    try {
      localStorage.setItem(key, 'off');
      service.setExclusion.and.returnValue(of(status));
      component.exclude(show, 2, 3);
      expect(service.setExclusion).toHaveBeenCalledTimes(1);
    } finally {
      if (previous === null) localStorage.removeItem(key);
      else localStorage.setItem(key, previous);
    }
  }));

  afterEach(() => localStorage.removeItem(includeSpecialsKey));

  it('warns before excluding or restoring shared episode rules when routine confirmations are off', fakeAsync(() => {
    const result = status.result!;
    const show = result.shows[0];
    const rule = { tmdbId: show.tmdbId, name: show.name, library: 'TV, Archive', season: 2, episode: 3 };
    const sharedStatus = { ...status, result: { ...result, shows: [...result.shows, { ...show, library: 'Archive' }] },
      exclusions: [rule] };
    service.status.and.returnValue(of(sharedStatus));
    service.setExclusion.and.returnValue(of(status));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    const key = 'gaps-confirm-exclusions.episodes';
    const previous = localStorage.getItem(key);
    try {
      localStorage.setItem(key, 'off');
      component.library = 'TV';
      component.exclude(show);
      expect(component.pendingAction?.message).toContain('Archive, TV');
      expect(service.setExclusion).not.toHaveBeenCalled();
      component.pendingAction = null;

      component.displayExclusions(true);
      component.exclusionLibrary = 'TV';
      component.restore(component.visibleExclusions[0], 2, 3);
      expect(component.pendingAction?.message).toContain('Archive, TV');
      expect(service.setExclusion).not.toHaveBeenCalled();
      confirmExclusion(fixture);
      expect(service.setExclusion).toHaveBeenCalledOnceWith('jellyfin', {
        tmdbId: show.tmdbId, name: show.name, season: 2, episode: 3,
      }, false);
    } finally {
      if (previous === null) localStorage.removeItem(key);
      else localStorage.setItem(key, previous);
    }
  }));

  it('starts with the last scanned libraries and remembers an empty next-scan selection', fakeAsync(() => {
    TestBed.overrideProvider(ActiveServerService, { useValue: { getActive: () => of({
      source: 'jellyfin', server: 'Episode selection test', libraries: [
        { title: 'TV', type: 'tvshows' }, { title: 'Archive', type: 'tvshows' },
        { title: 'Other', type: 'tvshows' },
      ],
    }) } });
    const storageKey = 'gaps2.scan-libraries.' + JSON.stringify(['episodes', 'jellyfin', 'Episode selection test']);
    localStorage.removeItem(storageKey);
    try {
      const fixture = TestBed.createComponent(TvCompletenessComponent);
      fixture.detectChanges();
      tick();
      const component = fixture.componentInstance;
      expect(component.selected).toEqual(['TV', 'Archive']);
      component.toggleLibrary('TV');
      component.toggleLibrary('Archive');
      component.refresh();
      tick();
      expect(component.selected).toEqual([]);
      expect(component.visibleShows.map(show => show.name)).toEqual(['First Show', 'Second Show']);
      fixture.destroy();

      const nextFixture = TestBed.createComponent(TvCompletenessComponent);
      nextFixture.detectChanges();
      tick();
      expect(nextFixture.componentInstance.selected).toEqual([]);
      expect(nextFixture.componentInstance.visibleShows.length).toBe(2);
      expect(service.scan).not.toHaveBeenCalled();
    } finally {
      localStorage.removeItem(storageKey);
    }
  }));

  it('loads saved results and filters them by library and title', fakeAsync(() => {
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    component.library = 'Archive';
    component.query = 'second';
    fixture.detectChanges();
    expect(component.visibleShows.map(show => show.name)).toEqual(['Second Show']);
    expect(fixture.nativeElement.textContent).toContain('1 incomplete TV show');
    component.query = 'first';
    fixture.detectChanges();
    expect(component.visibleShows).toEqual([]);
    expect(fixture.nativeElement.textContent).toContain('0 incomplete TV shows');
    expect(fixture.nativeElement.querySelector('.show-poster')?.getAttribute('src')).toBeUndefined();
  }));

  it('counts shows in both pagers and keeps show actions outside the expansion', fakeAsync(() => {
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    expect(page.querySelectorAll('.show-row .exclude-show-button').length).toBe(2);
    page.querySelector<HTMLButtonElement>('.show-toggle')!.click();
    fixture.detectChanges();
    page.querySelector<HTMLButtonElement>('.season-toggle')!.click();
    fixture.detectChanges();
    expect(page.querySelector('.season-episodes .episode-number')?.textContent).toContain('S02E03');
    const filters = page.querySelectorAll<HTMLButtonElement>('.episode-results .segmented-control .episode-view');
    expect(filters.length).toBe(3);
    filters[0].click();
    fixture.detectChanges();
    expect(page.querySelector('.show-toggle')?.getAttribute('aria-expanded')).toBe('true');
    expect(page.querySelector('.season-episodes')?.textContent).toContain('Owned Return');
    expect(page.querySelector('.show-table .episode-view')).toBeNull();
    const pagers = page.querySelectorAll('app-result-pagination nav');
    expect(pagers.length).toBe(2);
    pagers.forEach(nav => expect(nav.textContent).toContain('Shows 1–2 of 2'));
  }));

  it('keeps identical seasons independent across libraries and global episode views', fakeAsync(() => {
    const first = status.result!.shows[0];
    const second = { ...first, library: 'Archive', seasons: [
      { ...first.seasons[2], episodes: first.seasons[2].episodes.slice(1) },
    ] };
    service.status.and.returnValue(of({ ...status, result: { ...status.result!, shows: [first, second] } }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    const views = page.querySelectorAll<HTMLButtonElement>('.episode-view');
    expect(Array.from(views, button => button.textContent?.trim())).toEqual(['All (4)', 'Owned (2)', 'Missing (2)']);
    page.querySelectorAll<HTMLButtonElement>('.show-toggle').forEach(button => button.click());
    fixture.detectChanges();
    const seasons = page.querySelectorAll<HTMLButtonElement>('.season-toggle');
    expect(seasons.length).toBe(2);
    seasons.forEach(button => button.click());
    fixture.detectChanges();
    expect(page.querySelectorAll('.season-episodes').length).toBe(2);
    expect(seasons[0].getAttribute('aria-controls')).not.toBe(seasons[1].getAttribute('aria-controls'));
    seasons[1].click();
    fixture.detectChanges();
    expect(seasons[0].getAttribute('aria-expanded')).toBe('true');
    views[1].click();
    fixture.detectChanges();
    expect(page.querySelectorAll('.show-row').length).toBe(1);
    expect(page.querySelector('.season-episodes')?.textContent).toContain('Owned Return');
    views[2].click();
    fixture.detectChanges();
    expect(page.querySelectorAll('.show-open').length).toBe(2);
    expect(page.querySelectorAll('.season-episodes').length).toBe(1);
    page.querySelector<HTMLButtonElement>('.show-toggle')!.click();
    fixture.detectChanges();
    expect(page.querySelectorAll('.show-open').length).toBe(1);
    expect(service.scan).not.toHaveBeenCalled();
  }));

  it('keeps shared rules in each library and does not lose older or special exclusions', fakeAsync(() => {
    const rules = [
      { tmdbId: 1, name: 'First', library: 'TV, Archive', season: 0, episode: 1 },
      { tmdbId: 1, name: 'First', library: 'TV, Archive', season: 2, episode: 3 },
      { tmdbId: 2, name: '', season: 0, episode: null },
    ];
    service.status.and.returnValue(of({ ...status, exclusions: rules }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    component.displayExclusions(true);
    expect(component.exclusionLibraries).toEqual(['Archive', 'TV']);
    expect(component.visibleExclusions.length).toBe(1);
    expect(component.visibleExclusions[0].exclusion?.episodeCount).toBe(1);
    component.setIncludeSpecials(true);
    expect(component.includeSpecials).toBeFalse();
    expect(component.visibleExclusions.map(s => s.name)).toContain('TMDB #2');
    component.exclusionLibrary = 'Archive';
    expect(component.visibleExclusions.length).toBe(1);
    expect(component.visibleExclusions[0].exclusion?.episodeCount).toBe(2);
    component.exclusionLibrary = 'TV';
    expect(component.visibleExclusions.length).toBe(1);
  }));

  it('distinguishes four rules from two episodes and isolates exclusion filters', fakeAsync(() => {
    const first = { tmdbId: 1, name: 'First Show', library: 'TV', season: 2 };
    const exclusions = [
      { ...first, episode: 3 }, { ...first, episode: 4 },
      { ...first, tmdbId: 2, name: 'Second Show', episode: null },
      { tmdbId: 3, name: 'Third Show', season: null, episode: null },
    ];
    service.status.and.returnValue(of({ ...status, exclusions }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    const page: HTMLElement = fixture.nativeElement;
    component.query = 'second';
    component.displayExclusions(true);
    fixture.detectChanges();
    expect(page.textContent).toContain('Exclusions (4)');
    expect(page.querySelectorAll('.show-row').length).toBe(3);
    expect(page.querySelector('.episode-count')?.textContent?.trim()).toBe('2');
    expect(page.querySelectorAll('.episode-count')[1]?.textContent?.trim()).toBe('—');
    expect(page.querySelector('.show-row .exclude-show-button')?.textContent).toContain('Restore show');
    const search = page.querySelector<HTMLInputElement>('.result-filters input[type=search]')!;
    search.value = 'first';
    search.dispatchEvent(new Event('input'));
    tick();
    fixture.detectChanges();
    expect(page.querySelectorAll('.show-row').length).toBe(1);
    component.displayExclusions(false);
    expect(component.query).toBe('second');
  }));

  it('renders and restores a show, season and episode exclusion in the results tables', fakeAsync(() => {
    const exclusion = { tmdbId: 1, name: 'First Show', season: 2, episode: 3, episodeName: 'Aired Episode',
      posterUrl: '/first-poster.jpg', library: 'TV' };
    const exclusions = [{ ...exclusion, season: null, episode: null }, { ...exclusion, episode: null }, exclusion];
    service.status.and.returnValue(of({ ...status, result: null, exclusions }));
    service.setExclusion.and.returnValue(of({ ...status, result: null, exclusions: exclusions.slice(0, 2) }));

    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.componentInstance.displayExclusions(true);
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    expect(page.querySelector('.show-table .show-poster')?.getAttribute('src')).toBe('/first-poster.jpg');
    page.querySelector<HTMLButtonElement>('.show-toggle')!.click();
    fixture.detectChanges();
    expect(page.querySelector('.exclude-show-button')?.textContent).toContain('Restore show');
    expect(page.querySelector('.season-row .badge')?.textContent).toContain('Season excluded');
    page.querySelector<HTMLButtonElement>('.season-toggle')!.click();
    fixture.detectChanges();
    expect(page.querySelector('.season-episodes')?.textContent).toContain('Aired Episode');
    expect(page.querySelector('.show-table .episode-view')).toBeNull();
    expect(page.querySelectorAll('.episode-view').length).toBe(0);
    page.querySelector<HTMLButtonElement>('.episode-action button')!.click();
    confirmExclusion(fixture);
    fixture.detectChanges();
    expect(service.setExclusion).toHaveBeenCalledOnceWith('jellyfin',
      { tmdbId: 1, name: 'First Show', season: 2, episode: 3 }, false);
    expect(page.querySelector('.episode-table')?.textContent).not.toContain('Aired Episode');
  }));

  it('keeps result and exclusion pages separate and clamps after the last rule on a page is restored', fakeAsync(() => {
    const shows = Array.from({ length: 51 }, (_, index) =>
      ({ ...status.result!.shows[0], tmdbId: index + 1, name: `Show ${index + 1}` }));
    const exclusions = shows.map(show => ({ tmdbId: show.tmdbId, name: show.name, season: null, episode: null }));
    const state = { ...status, result: { ...status.result!, shows }, exclusions };
    service.status.and.returnValue(of(state));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    const component = fixture.componentInstance;
    component.page = 2;
    component.displayExclusions(true);
    expect(component.page).toBe(1);
    component.page = 2;
    component.displayExclusions(false);
    expect(component.page).toBe(2);
    component.displayExclusions(true);
    expect(component.page).toBe(2);

    component.display = 'cards';
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelectorAll('.page-picker').length).toBe(0);
    expect(fixture.nativeElement.querySelectorAll('.show-row').length).toBe(51);
    component.display = 'table';
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelectorAll('.page-picker').length).toBe(2);
    expect(component.page).toBe(2);

    const last = component.excludedShows[50];
    service.setExclusion.and.returnValue(of({ ...state, exclusions: exclusions.filter(rule => rule.tmdbId !== last.tmdbId) }));
    component.restore(last);
    confirmExclusion(fixture);
    fixture.detectChanges();
    expect(component.page).toBe(1);
    expect(fixture.nativeElement.querySelector('app-result-pagination select').disabled).toBeTrue();
    component.displayExclusions(false);
    expect(component.page).toBe(2);
    fixture.destroy();
  }));

  it('hides specials-only shows and recalculates missing counts without rescanning', fakeAsync(() => {
    localStorage.setItem(includeSpecialsKey, 'true');
    const [first, second] = status.result!.shows;
    const specials = { ...first.seasons[0], missingCount: 1, episodes: [
      { ...first.seasons[0].episodes[0], owned: false },
    ] };
    const mixed = {
      ...first, affectedSeasonCount: 2, missingEpisodeCount: 2,
      seasons: [specials, ...first.seasons.slice(1)],
    };
    service.status.and.returnValue(of({ ...status, result: {
      ...status.result!, shows: [mixed, { ...second, seasons: [specials] }, { ...mixed, library: 'Archive' }],
    } }));

    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    const toggle = page.querySelector<HTMLInputElement>('#include-specials')!;
    expect(toggle.checked).toBeTrue();
    expect(page.querySelector('#episode-results-title')?.textContent).toContain('3 incomplete TV shows');
    page.querySelector<HTMLButtonElement>('.show-toggle')!.click();
    fixture.detectChanges();
    expect(page.querySelector('.episode-table')?.textContent).toContain('Specials');

    toggle.click();
    fixture.detectChanges();
    expect(page.querySelector('#episode-results-title')?.textContent).toContain('2 incomplete TV shows');
    expect(page.querySelectorAll('.show-row').length).toBe(2);
    expect(page.querySelector('.show-row .count-col')?.textContent?.trim()).toBe('1');
    expect(page.querySelector('.show-row .episode-count')?.textContent?.trim()).toBe('1');
    expect(page.querySelector('.episode-table')?.textContent).not.toContain('Specials');

    toggle.click();
    fixture.detectChanges();
    expect(page.querySelectorAll('.show-row').length).toBe(3);
    expect(page.querySelector('.show-row .episode-count')?.textContent?.trim()).toBe('2');
    expect(page.querySelector('.episode-table')?.textContent).toContain('Specials');
    expect(service.scan).not.toHaveBeenCalled();
  }));

  it('excludes specials by default and remembers the last selection', fakeAsync(() => {
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    const toggle = page.querySelector<HTMLInputElement>('#include-specials')!;
    expect(toggle.checked).toBeFalse();
    toggle.click();
    expect(localStorage.getItem(includeSpecialsKey)).toBe('true');

    const nextFixture = TestBed.createComponent(TvCompletenessComponent);
    nextFixture.detectChanges();
    tick();
    nextFixture.detectChanges();
    const nextPage: HTMLElement = nextFixture.nativeElement;
    expect(nextPage.querySelector<HTMLInputElement>('#include-specials')!.checked).toBeTrue();
  }));

  it('shows posters, mobile summary details, scan progress, and missing episodes by default', fakeAsync(() => {
    service.status.and.returnValue(of({
      ...status, scanning: true, progress: { processed: 1, total: 4, currentShow: 'First Show' },
    }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.detectChanges();
    const page: HTMLElement = fixture.nativeElement;
    const progress = page.querySelector('[role="progressbar"]');
    expect(progress?.getAttribute('aria-valuenow')).toBe('25');
    expect(page.textContent).toContain('1 / 4 shows checked');
    expect(page.querySelector<HTMLImageElement>('.show-poster')?.getAttribute('src')).toBe('/first-poster.jpg');
    expect(page.querySelector('.show-poster-placeholder')).not.toBeNull();
    const metadata = page.querySelector('.show-metadata')?.textContent;
    expect(metadata).toContain('2020');
    expect(metadata).toContain('TV');
    expect(metadata).toContain('Affected seasons (1)');
    expect(page.querySelector('.show-missing-count')?.textContent).toContain('Missing episodes');
    const tmdbLink = page.querySelector<HTMLAnchorElement>('.tmdb-link')!;
    expect(tmdbLink.getAttribute('href')).toBe('https://www.themoviedb.org/tv/1');
    expect(tmdbLink.getAttribute('target')).toBe('_blank');

    page.querySelector<HTMLButtonElement>('.show-toggle')!.click();
    fixture.detectChanges();
    expect(fixture.componentInstance.episodeView).toBe('missing');
    page.querySelector<HTMLButtonElement>('.season-toggle')!.click();
    fixture.detectChanges();
    expect(page.textContent).toContain('Aired Episode');
    expect(page.textContent).not.toContain('Owned Premiere');
  }));

  it('polls a manual scan until the results are ready', fakeAsync(() => {
    service.status.and.returnValues(of(status), of({ ...status, scanning: true, manual: true, result: null }), of(status));
    service.scan.and.returnValue(of({ scanning: true }));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.componentInstance.scan();
    tick();
    expect(service.scan).toHaveBeenCalledOnceWith('jellyfin', ['TV']);
    expect(fixture.componentInstance.scanning).toBeTrue();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.episode-results')).toBeNull();
    expect(service.status.calls.mostRecent().args[1]?.['monitor']).toBeTrue();
    tick(2000);
    expect(fixture.componentInstance.scanning).toBeFalse();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.episode-results')).toBeTruthy();
  }));

  it('keeps the visible gaps if saving an exclusion fails', fakeAsync(() => {
    service.setExclusion.and.returnValue(throwError(() => ({ error: { error: 'Storage unavailable' } })));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.componentInstance.exclude(status.result!.shows[0]);
    confirmExclusion(fixture);
    expect(fixture.componentInstance.visibleShows.length).toBe(2);
    expect(fixture.componentInstance.error).toBe('Storage unavailable');
    expect(fixture.componentInstance.saving).toBeFalse();
  }));

  it('collapses Specials and seasons independently and keeps counts when filtering', fakeAsync(() => {
    localStorage.setItem(includeSpecialsKey, 'true');
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.componentInstance.episodeView = 'all';
    fixture.detectChanges();
    fixture.nativeElement.querySelector('.show-row td').click();
    fixture.detectChanges();

    const seasonButtons: HTMLButtonElement[] = Array.from(fixture.nativeElement.querySelectorAll('.season-toggle'));
    const specials = seasonButtons[0];
    const seasonTwo = seasonButtons[2];
    expect(specials.textContent).toContain('Specials');
    expect(specials.textContent).toContain('1/1 owned');
    expect(seasonTwo.textContent).toContain('1/2 owned');
    expect(seasonTwo.textContent).toContain('1 missing');
    expect(fixture.nativeElement.textContent).not.toContain('Bonus Episode');
    expect(fixture.nativeElement.textContent).not.toContain('Aired Episode');

    specials.closest('tr')!.querySelector('td')!.click();
    seasonTwo.click();
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Bonus Episode');
    expect(fixture.nativeElement.textContent).toContain('Aired Episode');
    specials.click();
    fixture.detectChanges();
    expect(specials.getAttribute('aria-expanded')).toBe('false');
    expect(seasonTwo.getAttribute('aria-expanded')).toBe('true');
    expect(fixture.nativeElement.textContent).not.toContain('Bonus Episode');
    expect(fixture.nativeElement.textContent).toContain('Aired Episode');

    fixture.componentInstance.episodeView = 'missing';
    fixture.detectChanges();
    expect(seasonTwo.textContent).toContain('1/2 owned');
    expect(fixture.nativeElement.textContent).not.toContain('Owned Return');
    expect(fixture.nativeElement.textContent).toContain('Aired Episode');
  }));

  it('collapses from the show counts and keeps season exclusion clicks separate', fakeAsync(() => {
    service.setExclusion.and.returnValue(of(status));
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.detectChanges();

    const page: HTMLElement = fixture.nativeElement;
    const showCount = page.querySelector<HTMLElement>('.show-row .episode-count')!;
    showCount.click();
    fixture.detectChanges();
    const seasonAction = page.querySelector<HTMLButtonElement>('.season-action button')!;
    const seasonToggle = seasonAction.closest('tr')!.querySelector<HTMLButtonElement>('.season-toggle')!;
    seasonToggle.click();
    fixture.detectChanges();

    seasonAction.parentElement!.click();
    fixture.detectChanges();
    expect(seasonToggle.getAttribute('aria-expanded')).toBe('true');
    expect(service.setExclusion).not.toHaveBeenCalled();

    seasonAction.click();
    confirmExclusion(fixture);
    fixture.detectChanges();
    expect(service.setExclusion).toHaveBeenCalledOnceWith(
      'jellyfin', { tmdbId: 1, name: 'First Show', season: 2, episode: null }, true,
    );
    expect(seasonToggle.getAttribute('aria-expanded')).toBe('true');
    expect(page.textContent).toContain('Aired Episode');

    showCount.click();
    fixture.detectChanges();
    expect(page.querySelector('.episode-details')).toBeNull();
  }));

  it('shows exact missing episodes and restores monitoring without rescanning', fakeAsync(() => {
    const exclusion = { tmdbId: 1, name: 'First Show', season: 2, episode: 3 };
    service.setExclusion.and.returnValues(
      of({ ...status, exclusions: [exclusion], result: {
        ...status.result!, incompleteCount: 1, shows: status.result!.shows.slice(1),
      } }),
      of(status),
    );
    const fixture = TestBed.createComponent(TvCompletenessComponent);
    fixture.detectChanges();
    tick();
    fixture.componentInstance.episodeView = 'all';
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).not.toContain('Aired Episode');
    const show = fixture.nativeElement.querySelector('.show-toggle') as HTMLButtonElement;
    show.click();
    fixture.detectChanges();
    expect(show.getAttribute('aria-expanded')).toBe('true');
    expect(fixture.nativeElement.textContent).toContain('Season 2');
    const seasons = Array.from(fixture.nativeElement.querySelectorAll('.season-toggle')) as HTMLButtonElement[];
    seasons.find(button => button.textContent?.includes('Season 1'))!.click();
    seasons.find(button => button.textContent?.includes('Season 2'))!.click();
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Aired Episode');
    expect(fixture.nativeElement.textContent).toContain('Owned Premiere');
    const click = (label: string) => {
      const buttons = Array.from(fixture.nativeElement.querySelectorAll('button')) as HTMLButtonElement[];
      buttons.find(button => button.textContent?.trim() === label)!.click();
      fixture.detectChanges();
    };
    click('Owned (2)');
    expect(fixture.nativeElement.textContent).toContain('Owned Premiere');
    expect(fixture.nativeElement.textContent).not.toContain('Aired Episode');
    expect(fixture.nativeElement.querySelector('.episode-action button')).toBeNull();
    click('Missing (2)');
    expect(fixture.nativeElement.textContent).toContain('Aired Episode');
    expect(fixture.nativeElement.textContent).not.toContain('Owned Premiere');
    click('Exclude');
    confirmExclusion(fixture);
    expect(service.setExclusion).toHaveBeenCalledWith('jellyfin', exclusion, true);
    expect(fixture.nativeElement.textContent).toContain('1 incomplete TV show');
    click('Exclusions (1)');
    const page: HTMLElement = fixture.nativeElement;
    page.querySelector<HTMLButtonElement>('.show-toggle')!.click();
    fixture.detectChanges();
    page.querySelector<HTMLButtonElement>('.season-toggle')!.click();
    fixture.detectChanges();
    click('Restore');
    confirmExclusion(fixture);
    expect(service.setExclusion).toHaveBeenCalledWith('jellyfin', exclusion, false);
    expect(fixture.nativeElement.textContent).toContain('No monitoring exclusions.');
    click('Missing (2)');
    expect(fixture.nativeElement.textContent).toContain('Aired Episode');
    click('All (4)');
    expect(fixture.nativeElement.textContent).toContain('Owned Premiere');
    expect(service.scan).not.toHaveBeenCalled();
  }));
});
