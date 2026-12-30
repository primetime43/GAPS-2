import { fakeAsync, flushMicrotasks, TestBed, tick } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { of, Subject, throwError } from 'rxjs';
import { ActiveServerService } from '../../services/active-server.service';
import { AudioAnalysisService, AudioItem, AudioProfile } from '../../services/audio-analysis.service';
import { ExportService } from '../../services/export.service';
import { I18nService } from '../../services/i18n.service';
import { PreferencesService } from '../../services/preferences.service';
import { AudioAnalysisComponent } from './audio-analysis.component';

describe('Audio Languages settings help', () => {
  it('localizes the settings and opens and dismisses the preferred language help', () => {
    TestBed.configureTestingModule({
      imports: [AudioAnalysisComponent],
      providers: [
        provideRouter([]),
        { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Test', libraries: [] }) } },
        { provide: AudioAnalysisService, useValue: { profiles: () => of({ profiles: [], languages: [{ code: 'fr', name: 'French' }] }) } },
        { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
      ],
    });
    const i18n = TestBed.inject(I18nService);
    i18n.use('fr');
    try {
      const fixture = TestBed.createComponent(AudioAnalysisComponent);
      fixture.detectChanges();
      const page: HTMLElement = fixture.nativeElement;
      const preferred = page.querySelector<HTMLSelectElement>('#audio-preferred')!;
      const tooltip = page.querySelector('#audio-preferred-help')!;
      const help = tooltip.closest('app-audio-setting-help')!;
      const button = help.querySelector('button')!;
      expect(page.querySelector('h1')?.textContent).toContain('Langues audio');
      expect(preferred.textContent).toContain('français');
      expect(preferred.getAttribute('aria-describedby')).toBe('audio-preferred-help');
      expect(button.getAttribute('aria-label')).toBe('Aide pour Langue préférée');
      expect(tooltip.textContent).toContain('disponible uniquement en anglais');
      expect(page.querySelector('#audio-required-help')?.textContent).toContain('les deux sont nécessaires');
      button.click();
      fixture.detectChanges();
      expect(help.classList.contains('help-open')).toBeTrue();
      button.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      fixture.detectChanges();
      expect(help.classList.contains('help-dismissed')).toBeTrue();
      expect(help.classList.contains('help-open')).toBeFalse();
    } finally {
      i18n.use('en');
    }
  });
});

describe('Audio Languages starter configuration', () => {
  it('suggests one compatible library and leaves the draft unsaved until the user acts', () => {
    const api = { profiles: () => of({ profiles: [], languages: [] }), save: jasmine.createSpy('save'), scan: jasmine.createSpy('scan') };
    TestBed.configureTestingModule({
      imports: [AudioAnalysisComponent],
      providers: [
        provideRouter([]),
        { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Test', libraries: [
          { title: '4K Movies', type: 'movie' }, { title: 'Favorites', type: 'movie' },
          { title: 'Archive Shows', type: 'show' }, { title: 'TV Shows', type: 'show' },
        ] }) } },
        { provide: AudioAnalysisService, useValue: api },
        { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: 'Favorites' }) } },
      ],
    });
    const fixture = TestBed.createComponent(AudioAnalysisComponent);
    fixture.detectChanges();
    const component = fixture.componentInstance;
    expect(component.draft).toEqual({ name: 'Favorites', kind: 'movie', libraries: ['Favorites'], preferred: null,
      required: [], minimum: 1, multilingual: false, schedule: null });
    expect(component.canSave).toBeTrue();
    component.setKind('tv');
    expect(component.draft.name).toBe('TV Shows');
    expect(component.draft.libraries).toEqual(['TV Shows']);
    component.draft.name = 'My scan';
    component.setKind('movie');
    expect(component.draft.name).toBe('My scan');
    expect(component.draft.libraries).toEqual(['Favorites']);
    expect(api.save).not.toHaveBeenCalled();
    expect(api.scan).not.toHaveBeenCalled();
  });
});

describe('Audio Languages collection results', () => {
  it('restores a full collection across libraries without removing an individual rule or resetting results', fakeAsync(() => {
    const rules = { 'collection/saga': 'Saga', 'item/1': 'First', 'item/old': 'Legacy' };
    const profile: AudioProfile = { id: 'scope', name: 'French', kind: 'movie', libraries: ['Movies', 'Animation'],
      preferred: 'fr', required: ['fr'], minimum: 1, multilingual: false, schedule: null, exclusions: rules };
    const first: AudioItem = { id: '1', title: 'First', library: 'Movies', year: 2020, posterUrl: null,
      seriesId: null, seriesTitle: null, season: null, episode: null, collections: [{ id: 'saga', name: 'Saga' }],
      languages: ['en'], missing: ['fr'], unknown: null, status: 'issues', missingPreferred: true, belowMinimum: false };
    const rows = [first, { ...first, id: '2', title: 'Second', library: 'Animation', year: 2021 },
      ...Array.from({ length: 51 }, (_, n) => ({ ...first, id: 'm' + n, title: 'Movie ' + n,
        posterUrl: '/film', collections: [{ id: 'c' + n, name: 'Movie collection ' + n, posterUrl: '/saga' }] }))];
    const exclude = jasmine.createSpy('exclude').and.returnValues(throwError(() => ({})),
      of({ 'item/1': 'First', 'item/old': 'Legacy' }), of({ 'item/1': 'First' }));
    const exportRows = jasmine.createSpy('exportRows').and.resolveTo();
    TestBed.configureTestingModule({
      imports: [AudioAnalysisComponent],
      providers: [
        provideRouter([]),
        { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Scope', libraries: [] }) } },
        { provide: AudioAnalysisService, useValue: {
          profiles: () => of({ profiles: [profile], languages: [] }),
          status: () => of({ profile, result: { settings: profile, completedAt: '2026-12-16T10:00:00Z', rows } }),
          exclude,
        } },
        { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
        { provide: ExportService, useValue: { exportRows } },
      ],
    });
    const keys = ['gaps2.audio-profile.["plex","Scope"]', 'gaps2.audio-filters.scope', 'gaps2.audio-layout.scope'];
    keys.forEach(key => localStorage.removeItem(key));
    const fixture = TestBed.createComponent(AudioAnalysisComponent);
    try {
      fixture.detectChanges();
      flushMicrotasks();
      fixture.detectChanges();
      const c = fixture.componentInstance;
      const root: HTMLElement = fixture.nativeElement;
      c.setDisplay('cards');
      fixture.detectChanges();
      expect(root.querySelector('.page-picker')).toBeNull();
      expect(c.pageGroups.length).toBeGreaterThan(50);
      const poster = root.querySelector<HTMLImageElement>('.audio-group-card .audio-group-toggle img')!;
      expect(poster.getAttribute('src')).toBe('/film');
      poster.dispatchEvent(new Event('error'));
      expect(poster.getAttribute('src')).toBe('/saga');
      poster.dispatchEvent(new Event('error'));
      expect(poster.hidden).toBeTrue();
      c.setDisplay('table');
      c.filters.query = 'Movie';
      c.changeFilters();
      c.setSort('year');
      c.toggleSortDirection();
      c.goToPage(2, root);
      c.showExclusions = true;
      fixture.detectChanges();
      expect(c.results.count).toBe(2);
      expect(root.querySelectorAll('.audio-item').length).toBe(2);
      expect(root.querySelector('.audio-unavailable')?.textContent).toContain('Legacy');
      expect(root.querySelector('.audio-collection')?.textContent).toContain('2 libraries');
      c.filters.grouped = false;
      c.filters.library = 'Animation';
      c.changeFilters();
      c.setSort('issues');
      fixture.detectChanges();
      expect(c.results.count).toBe(1);
      expect(root.querySelector('td.audio-action-cell')?.textContent).toContain('Via collection');
      const restore = () => {
        root.querySelector<HTMLButtonElement>('.audio-action-cell button')!.click();
        fixture.detectChanges();
        expect(root.querySelector('dialog')?.textContent).toContain('2 movies · Animation, Movies');
      };
      restore();
      root.querySelector<HTMLButtonElement>('dialog .btn-cancel')!.click();
      fixture.detectChanges();
      expect(exclude).not.toHaveBeenCalled();
      void c.exportResults('csv');
      flushMicrotasks();
      expect(exportRows.calls.mostRecent().args[0][0].Exclusions).toBe('Saga');
      for (const remaining of [1, 0]) {
        restore();
        root.querySelector<HTMLButtonElement>('dialog .btn-confirm')!.click();
        fixture.detectChanges();
        expect(exclude).toHaveBeenCalledWith('plex', 'scope', 'collection/saga', false);
        expect(c.results.count).toBe(remaining);
      }
      c.resetFilters();
      fixture.detectChanges();
      expect(c.results.count).toBe(1);
      root.querySelector<HTMLButtonElement>('.audio-unavailable button')!.click();
      fixture.detectChanges();
      root.querySelector<HTMLButtonElement>('dialog[open] .btn-confirm')!.click();
      fixture.detectChanges();
      expect(c.exclusions).toEqual({ 'item/1': 'First' });
      c.showExclusions = false;
      fixture.detectChanges();
      expect(c.page).toBe(2);
      expect(c.sort).toBe('year');
      expect(c.sortDirection).toBe('desc');
      expect(c.filters.query).toBe('Movie');
    } finally {
      fixture.destroy();
      keys.forEach(key => localStorage.removeItem(key));
    }
  }));

  it('returns to issues only when a collection is reopened after explicitly showing all movies', fakeAsync(() => {
    const profile: AudioProfile = { id: 'test', name: 'Movies', kind: 'movie', libraries: ['Movies'], preferred: 'en',
      required: [], minimum: 1, multilingual: false, schedule: null, exclusions: {} };
    const issue: AudioItem = { id: '1', title: 'Missing English', library: 'Movies', year: 2020, posterUrl: null,
      seriesId: null, seriesTitle: null, season: null, episode: null, collections: [{ id: 'collection', name: 'Example Collection' }],
      languages: ['ja'], missing: ['en'], unknown: null, status: 'issues', missingPreferred: true, belowMinimum: false };
    const exportRows = jasmine.createSpy('exportRows').and.resolveTo();
    TestBed.configureTestingModule({
      imports: [AudioAnalysisComponent],
      providers: [
        provideRouter([]),
        { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Test filter', libraries: [] }) } },
        { provide: AudioAnalysisService, useValue: {
          profiles: () => of({ profiles: [profile], languages: [] }),
          status: () => of({ profile, result: { settings: profile, completedAt: '2026-12-16T10:00:00Z', rows: [issue,
            { ...issue, id: '2', title: 'English available', languages: ['en'], missing: [], status: 'compliant', missingPreferred: false },
          ] } }),
        } },
        { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
        { provide: ExportService, useValue: { exportRows } },
      ],
    });
    const profileStorage = 'gaps2.audio-profile.["plex","Test filter"]';
    const filtersStorage = 'gaps2.audio-filters.test';
    const layoutStorage = 'gaps2.audio-layout.test';
    localStorage.removeItem(profileStorage);
    localStorage.removeItem(filtersStorage);
    localStorage.removeItem(layoutStorage);
    const fixture = TestBed.createComponent(AudioAnalysisComponent);
    try {
      fixture.detectChanges();
      flushMicrotasks();
      fixture.detectChanges();
      const page: HTMLElement = fixture.nativeElement;
      const clickGrouping = (selector: string) => {
        page.querySelector<HTMLButtonElement>(selector)!.click();
        fixture.detectChanges();
      };
      clickGrouping('.audio-fold');
      expect(page.querySelector('.audio-item')).toBeNull();
      clickGrouping('.audio-fold');
      expect(page.querySelectorAll('.audio-item').length).toBe(2);
      clickGrouping('.audio-grouping button:last-child');
      expect(page.querySelector('.audio-membership')?.textContent).toContain('Collection · Example');
      expect(page.querySelector('.audio-fold')).toBeNull();
      expect(fixture.componentInstance.rangeLabel).toBe('audio.movieRange');
      expect(fixture.componentInstance.advancedFilterCount).toBe(0);
      clickGrouping('.audio-grouping button:first-child');
      const view = page.querySelector<HTMLSelectElement>('#audio-view')!;
      view.value = 'issues';
      view.dispatchEvent(new Event('change'));
      fixture.detectChanges();
      const toggle = page.querySelector<HTMLButtonElement>('.audio-group-toggle')!;
      const rowCount = () => page.querySelectorAll('.audio-result-list .audio-item').length;
      expect(page.querySelectorAll('.audio-table thead').length).toBe(1);
      expect(page.querySelectorAll('.page-picker').length).toBe(2);
      expect(rowCount()).toBe(1);
      expect(toggle.getAttribute('aria-expanded')).toBe('true');
      toggle.click();
      fixture.detectChanges();
      expect(rowCount()).toBe(0);
      toggle.click();
      fixture.detectChanges();
      expect(rowCount()).toBe(1);
      page.querySelector<HTMLButtonElement>('.audio-result-list button[aria-pressed]')!.click();
      fixture.detectChanges();
      expect(rowCount()).toBe(2);
      toggle.click();
      fixture.detectChanges();
      toggle.click();
      fixture.detectChanges();
      expect(rowCount()).toBe(1);
      expect(page.querySelector('.audio-result-list')?.textContent).toContain('Missing English');
      expect(page.querySelector('.audio-result-list')?.textContent).not.toContain('English available');
      expect(page.querySelector('.audio-result-list > table')).not.toBeNull();
      fixture.componentInstance.setDisplay('cards');
      fixture.detectChanges();
      expect(page.querySelector('.audio-result-list .audio-card')).not.toBeNull();
      expect(rowCount()).toBe(1);
      page.querySelector<HTMLButtonElement>('.audio-group-details button[aria-pressed]')!.click();
      fixture.detectChanges();
      expect(rowCount()).toBe(2);
      void fixture.componentInstance.exportResults('csv');
      expect(exportRows).toHaveBeenCalledOnceWith([jasmine.objectContaining({ Title: 'Missing English', Status: 'Issues' })],
        'csv', 'gaps-audio', 'Audio');
      expect(JSON.parse(localStorage.getItem(layoutStorage)!).display).toBe('cards');
    } finally {
      fixture.destroy();
      localStorage.removeItem(profileStorage);
      localStorage.removeItem(filtersStorage);
      localStorage.removeItem(layoutStorage);
    }
  }));
});

describe('Audio Languages TV results', () => {
  it('confirms shared audio rules even when routine confirmations are off', () => {
    const profile: AudioProfile = { id: 'shared-tv', name: 'Shared TV', kind: 'tv', libraries: ['TV', 'Archive'],
      preferred: null, required: [], minimum: 1, multilingual: false, schedule: null, exclusions: {} };
    const episode: AudioItem = { id: 'pilot', title: 'Pilot', library: 'TV', year: 2020, posterUrl: null,
      seriesId: 'show', seriesTitle: 'Example Show', season: 1, episode: 1, collections: [], languages: ['en'],
      missing: [], unknown: null, status: 'compliant', missingPreferred: false, belowMinimum: false };
    const exclude = jasmine.createSpy('exclude').and.returnValue(of({}));
    TestBed.configureTestingModule({
      imports: [AudioAnalysisComponent],
      providers: [
        provideRouter([]),
        { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Shared', libraries: [] }) } },
        { provide: AudioAnalysisService, useValue: {
          profiles: () => of({ profiles: [], languages: [] }), exclude,
        } },
        { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
      ],
    });
    const component = TestBed.createComponent(AudioAnalysisComponent).componentInstance;
    component.id = profile.id;
    component.result = { settings: profile, completedAt: '2026-12-16T10:00:00Z', collectionWarning: false,
      rows: [episode, { ...episode, library: 'Archive' }, { ...episode, id: 'later', season: 2 }] };
    const key = 'gaps-confirm-exclusions.audioShows';
    const previous = localStorage.getItem(key);
    try {
      localStorage.setItem(key, 'off');
      for (const rule of ['show/show', 'show/show/season/1', 'item/pilot']) {
        component.setExclusion(rule, true, 'Example Show');
        expect(component.pendingCollection?.message).toContain('Archive, TV');
        expect(exclude).not.toHaveBeenCalled();
        component.pendingCollection = null;
      }
      component.setExclusion('show/show/season/1', false, 'Example Show');
      expect(component.pendingCollection?.message).toContain('Archive, TV');
      component.confirmCollection();
      expect(exclude).toHaveBeenCalledOnceWith('plex', profile.id, 'show/show/season/1', false);

      component.setExclusion('show/show/season/2', true, 'Example Show');
      expect(component.pendingCollection).toBeNull();
      expect(exclude).toHaveBeenCalledWith('plex', profile.id, 'show/show/season/2', true);
    } finally {
      if (previous === null) localStorage.removeItem(key);
      else localStorage.setItem(key, previous);
    }
  });

  it('restores a season separately from episode rules and keeps the show action scoped', fakeAsync(() => {
    const rules = { 'item/pilot': 'Pilot', 'show/bb/season/2': 'Breaking Bad', 'show/other': 'Other' };
    const profile: AudioProfile = { id: 'tv-rules', name: 'TV rules', kind: 'tv', libraries: ['TV'], preferred: 'fr',
      required: ['fr'], minimum: 1, multilingual: false, schedule: null, exclusions: rules };
    const pilot: AudioItem = { id: 'pilot', title: 'Pilot', library: 'TV', year: 2008, posterUrl: null,
      seriesId: 'bb', seriesTitle: 'Breaking Bad', season: 1, episode: 1, collections: [], languages: ['fr'],
      missing: [], unknown: null, status: 'compliant', missingPreferred: false, belowMinimum: false };
    const rows = [pilot, { ...pilot, season: 2, id: 'later', title: 'Later' },
      { ...pilot, seriesId: 'other', seriesTitle: 'Other', id: 'other', season: null }];
    const exclude = jasmine.createSpy('exclude').and.returnValues(
      of({ 'item/pilot': 'Pilot', 'show/other': 'Other' }), of({ 'item/pilot': 'Pilot' }));
    TestBed.configureTestingModule({
      imports: [AudioAnalysisComponent],
      providers: [
        provideRouter([]),
        { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Shows', libraries: [] }) } },
        { provide: AudioAnalysisService, useValue: {
          profiles: () => of({ profiles: [profile], languages: [] }),
          status: () => of({ profile, result: { settings: profile, completedAt: '2026-12-16T10:00:00Z', rows } }),
          exclude,
        } },
        { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
      ],
    });
    const fixture = TestBed.createComponent(AudioAnalysisComponent);
    try {
      fixture.detectChanges();
      flushMicrotasks();
      const c = fixture.componentInstance;
      c.showExclusions = true;
      fixture.detectChanges();
      const root: HTMLElement = fixture.nativeElement;
      const click = (selector: string) => {
        root.querySelector<HTMLButtonElement>(selector)!.click();
        fixture.detectChanges();
      };
      expect(c.episodeNumber({ ...pilot, season: null })).toBe('E01');
      expect(c.episodeNumber({ ...pilot, episode: null })).toBe('');
      expect(root.textContent).toContain('1 episode · 1 season');
      click('.audio-grouping button:last-child');
      expect(root.querySelector('.audio-flat .audio-membership')?.textContent).toBeTruthy();
      expect(c.rangeLabel).toBe('audio.episodeRange');
      expect(root.querySelector('.audio-flat .audio-action-cell button')).not.toBeNull();
      click('.audio-grouping button:first-child');
      click('.audio-group-toggle');
      expect(root.querySelectorAll('.audio-season-toggle').length).toBe(2);
      const season = root.querySelector<HTMLButtonElement>('.audio-season-row .audio-action-cell button')!;
      season.closest('tr')!.querySelector<HTMLButtonElement>('.audio-season-toggle')!.click();
      fixture.detectChanges();
      expect(root.querySelector('.audio-episodes:not([hidden])')?.textContent).toContain('Via season');
      expect(root.querySelector('.audio-episodes .audio-action-cell button')).toBeNull();
      click('.audio-season-row .audio-action-cell button');
      expect(exclude).not.toHaveBeenCalled();
      click('dialog[open] .btn-confirm');
      expect(exclude).toHaveBeenCalledWith('plex', 'tv-rules', 'show/bb/season/2', false);
      expect(root.querySelectorAll('.audio-season-toggle').length).toBe(1);
      click('.audio-group-table-row .audio-action-cell button');
      click('dialog[open] .btn-confirm');
      expect(exclude).toHaveBeenCalledWith('plex', 'tv-rules', 'show/other', false);
      expect(c.exclusions).toEqual({ 'item/pilot': 'Pilot' });
      click('.audio-season-toggle');
      expect(root.querySelector('.audio-episodes')?.textContent).toContain('S01E01');
      c.showExclusions = false;
      fixture.detectChanges();
      expect(c.results.count).toBe(2);
      expect(root.querySelector('.audio-season-toggle')).toBeNull();
    } finally {
      fixture.destroy();
      localStorage.removeItem('gaps2.audio-profile.["plex","Shows"]');
    }
  }));

  it('combines review filters and restores excluded episodes through the results tabs', fakeAsync(() => {
    const profile: AudioProfile = { id: 'test-tv', name: 'French TV', kind: 'tv', libraries: ['TV'], preferred: 'fr',
      required: [], minimum: 1, multilingual: false, schedule: null,
      exclusions: { 'item/2': 'Excluded episode', 'item/legacy': 'Legacy exclusion' } };
    const episode: AudioItem = { id: '1', title: 'Unspecified audio', library: 'TV', year: 2020, posterUrl: null,
      seriesId: 'show', seriesTitle: 'Example Show', season: 1, episode: 1, collections: [], languages: [],
      missing: [], unknown: 'unspecified', status: 'undetermined', missingPreferred: false, belowMinimum: false,
      webUrl: 'https://example.test/episode', seriesWebUrl: 'https://example.test/show', seasonWebUrl: 'https://example.test/season' };
    const exclude = jasmine.createSpy('exclude').and.returnValues(
      throwError(() => ({})), of({ 'item/legacy': 'Legacy exclusion' }), of({}),
    );
    TestBed.configureTestingModule({
      imports: [AudioAnalysisComponent],
      providers: [
        provideRouter([]),
        { provide: ActiveServerService, useValue: {
          getActive: () => of({ source: 'emby', typeLabel: 'Emby', server: 'Test TV results', libraries: [] }),
        } },
        { provide: AudioAnalysisService, useValue: {
          profiles: () => of({ profiles: [profile], languages: [] }),
          status: () => of({ profile, result: { settings: profile, versionAware: true, completedAt: '2026-12-16T10:00:00Z',
            rows: [episode, { ...episode, id: '2', episode: 2, title: 'Excluded episode' }] } }),
          exclude,
        } },
        { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
      ],
    });
    const fixture = TestBed.createComponent(AudioAnalysisComponent);
    const keys = ['gaps2.audio-profile.["emby","Test TV results"]', 'gaps2.audio-filters.test-tv'];
    keys.forEach(key => localStorage.removeItem(key));
    try {
      fixture.detectChanges();
      flushMicrotasks();
      fixture.detectChanges();
      const page: HTMLElement = fixture.nativeElement;
      const click = (selector: string) => {
        page.querySelector<HTMLElement>(selector)!.click();
        fixture.detectChanges();
      };
      const view = page.querySelector<HTMLSelectElement>('#audio-view')!;
      view.value = 'issues';
      view.dispatchEvent(new Event('change'));
      click('[aria-controls="audio-advanced-filters"]');
      flushMicrotasks();
      fixture.detectChanges();
      click('#audio-unknown');
      expect(view.value).toBe('issues');
      view.value = 'undetermined';
      view.dispatchEvent(new Event('change'));
      fixture.detectChanges();
      expect(page.querySelector<HTMLInputElement>('#audio-unknown')!.checked).toBeTrue();
      const count = page.querySelector<HTMLInputElement>('#audio-count')!;
      count.value = '1';
      count.dispatchEvent(new Event('input'));
      fixture.detectChanges();
      expect(page.querySelector('.audio-group-table-row')).toBeNull();
      click('.audio-count-control button');
      expect(JSON.parse(localStorage.getItem(keys[1])!)).toEqual(jasmine.objectContaining({
        view: 'undetermined', unknown: true, languageCount: null,
      }));
      expect(page.querySelector('.audio-group-table-row .audio-status-cell')?.textContent).toContain('Needs review');
      click('.audio-group-toggle');
      click('.audio-season-toggle');
      expect(Array.from(page.querySelectorAll<HTMLAnchorElement>('.audio-result-list a[target="_blank"]')).map(link => link.href))
        .toEqual(['https://example.test/show', 'https://example.test/season', 'https://example.test/episode']);

      const tabs = '[aria-labelledby="audio-results"] .segmented-control[aria-label="Last scan results"]';
      click(tabs + ' button:last-child');
      flushMicrotasks();
      fixture.detectChanges();
      expect(page.querySelector<HTMLSelectElement>('#audio-view')?.value).toBe('matching');
      expect(page.querySelectorAll('.page-picker').length).toBe(2);
      expect(page.querySelectorAll('.audio-result-list thead').length).toBe(1);
      click('.audio-exclusion-table .audio-group-toggle');
      click('.audio-exclusion-table .audio-season-toggle');
      const exclusionTable = page.querySelector<HTMLTableElement>('.audio-exclusion-table')!;
      expect(exclusionTable.querySelector('.audio-group-toggle')?.textContent).toContain('Example Show');
      expect(exclusionTable.querySelector('.audio-season-toggle')?.textContent).toContain('Season 1');
      expect(exclusionTable.querySelector('.audio-item')?.textContent).toContain('S01E02');
      expect(exclusionTable.querySelector('.audio-item')?.textContent).toContain('Excluded episode');
      expect(exclusionTable.textContent).toContain('Audio metadata unavailable');
      expect(exclusionTable.querySelector('tbody .audio-library-cell')?.textContent).toContain('TV');
      expect(exclusionTable.querySelector('tbody .audio-status-cell')?.textContent).toContain('Needs review');
      expect(page.querySelector<HTMLSelectElement>('app-result-pagination select')?.disabled).toBeTrue();
      const frame = window.frameElement as HTMLElement | null;
      if (frame) {
        const originalWidth = frame.style.width;
        try {
          for (const width of [320, 390]) {
            frame.style.width = `${width}px`;
            expect(window.innerWidth).toBe(width);
            expect(getComputedStyle(exclusionTable.tBodies[0].rows[0]).display).toBe('grid');
            expect(exclusionTable.scrollWidth).toBeLessThanOrEqual(exclusionTable.clientWidth);
          }
        } finally {
          frame.style.width = originalWidth;
        }
      }
      click('.audio-exclusion-table .audio-item .audio-action-cell button');
      expect(page.querySelector('dialog[open]')?.textContent).toContain('S01E02');
      click('dialog[open] .btn-confirm');
      expect(page.querySelector('.audio-exclusion-table')?.textContent).toContain('Excluded episode');
      click('.audio-exclusion-table .audio-item .audio-action-cell button');
      expect(page.querySelector('dialog[open]')?.textContent).toContain('S01E02');
      click('dialog[open] .btn-confirm');
      expect(exclude).toHaveBeenCalledWith('emby', profile.id, 'item/2', false);
      expect(page.querySelector('.audio-exclusion-table')?.textContent).toContain('Legacy exclusion');
      expect(page.querySelector('.audio-exclusion-table')?.textContent).not.toContain('Excluded episode');
      click('.audio-unavailable button');
      click('dialog[open] .btn-confirm');
      expect(exclude).toHaveBeenCalledWith('emby', profile.id, 'item/legacy', false);
      expect(page.querySelector('.audio-exclusion-table')).toBeNull();
      click(tabs + ' button:first-child');
      expect(page.querySelector('.audio-result-list')?.textContent).toContain('Excluded episode');
    } finally {
      fixture.destroy();
      keys.forEach(key => localStorage.removeItem(key));
    }
  }));
});

for (const kind of ['movie', 'tv']) {
  describe('Audio ' + kind + ' server pages', () => {
    it('refreshes only the selected profile, preserving draft, filters and display', fakeAsync(() => {
      const profile = { id: 'ref', name: 'Ref', kind, libraries: ['Library'], schedule: null,
        minimum: 1, multilingual: false, required: [], preferred: null, exclusions: {} };
      const saved = { profile, snapshotId: 'old', result: { settings: profile, rows: [], completedAt: '2026-01-01T00:00:00Z' } };
      const response = new Subject<any>();
      const api = {
        profiles: () => of({ profiles: [profile], languages: [] }),
        status: jasmine.createSpy().and.returnValues(of(saved), response),
        scan: jasmine.createSpy(),
        resultsPage: jasmine.createSpy().and.returnValue(of({ groups: [], codes: [], page: 1, total: 0 })),
      };
      TestBed.configureTestingModule({
        imports: [AudioAnalysisComponent],
        providers: [provideRouter([]),
          { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Reload', libraries: [] }) } },
          { provide: AudioAnalysisService, useValue: api },
          { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
        ],
      });
      const fixture = TestBed.createComponent(AudioAnalysisComponent);
      const c = fixture.componentInstance;
      try {
        fixture.detectChanges();
        c.draft.name = 'Unsaved';
        c.display = 'cards';
        const filters = c.filters;
        fixture.nativeElement.querySelector('.refresh').click();
        c.refreshResults();
        expect(api.status).toHaveBeenCalledTimes(2);
        expect(api.status).toHaveBeenCalledWith('plex', 'ref');
        expect(c.busy).toBeTrue();
        response.next({ ...saved, snapshotId: 'next' });
        expect(c.draft.name).toBe('Unsaved');
        expect(c.filters).toBe(filters);
        expect(c.display).toBe('cards');
        expect(c.busy).toBeFalse();
        expect(api.scan).not.toHaveBeenCalled();
        expect(api.resultsPage).toHaveBeenCalledTimes(2);
      } finally {
        fixture.destroy();
        localStorage.removeItem('gaps2.audio-profile.["plex","Reload"]');
      }
    }));

    it('suspends manual results even after reopening, then restores the saved page on cancellation', fakeAsync(() => {
      const profile = { id: 'manual', name: 'Manual', kind, libraries: ['Library'], schedule: null,
        minimum: 1, multilingual: false, required: [], preferred: null, exclusions: {} };
      const saved = { profile, snapshotId: 'old', result: { settings: profile, rows: [], completedAt: '2026-01-01T00:00:00Z' } };
      const progress = { trigger: 'manual', phase: 'queued', total: 1, processed: 0 };
      const api = {
        profiles: () => of({ profiles: [profile], languages: [] }),
        status: jasmine.createSpy().and.returnValues(of(saved), of({ ...saved, progress }), of(saved),
          of({ ...saved, progress: { ...progress, trigger: 'scheduled' } })),
        scan: () => of({}),
        progress: () => of({ progress: null, lastRun: { status: 'cancelled' } }),
        resultsPage: jasmine.createSpy().and.returnValue(of({ groups: [], codes: [], page: 1, total: 0 })),
      };
      TestBed.configureTestingModule({
        imports: [AudioAnalysisComponent],
        providers: [
          provideRouter([]),
          { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Manual', libraries: [] }) } },
          { provide: AudioAnalysisService, useValue: api },
          { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
        ],
      });
      const fixture = TestBed.createComponent(AudioAnalysisComponent);
      const c = fixture.componentInstance;
      const results = () => fixture.nativeElement.querySelector('.has-audio-results');
      try {
        fixture.detectChanges();
        expect(results()).toBeTruthy();
        c.runSavedScan();
        fixture.detectChanges();
        expect(results()).toBeNull();
        c.select(profile.id);
        fixture.detectChanges();
        expect(results()).toBeNull();
        const bar = fixture.nativeElement.querySelector('.audio-scan-progress [role="progressbar"]');
        expect(bar.hasAttribute('aria-valuenow')).toBeFalse();
        c.progress = {
          trigger: 'manual', phase: 'library', library: 'Library', processed: 1, total: 2,
          itemsProcessed: 1040, libraryItemsProcessed: 40, libraryItemsTotal: 100, cancelling: false,
        };
        fixture.detectChanges();
        expect(bar.getAttribute('aria-valuenow')).toBe('40');
        const info = fixture.nativeElement.querySelector('.audio-scan-progress .info');
        expect(info.textContent).toContain('Library 1 of 2');
        c.progress = { ...c.progress, processed: 2, library: 'Other', libraryItemsProcessed: 100 };
        fixture.detectChanges();
        expect(info.textContent).toContain('Library 2 of 2');
        expect(bar.getAttribute('aria-valuenow')).toBe('100');
        c.progress = { ...c.progress, phase: 'collections' };
        fixture.detectChanges();
        expect(bar.hasAttribute('aria-valuenow')).toBeFalse();
        expect(api.resultsPage).toHaveBeenCalledTimes(1);
        tick(500);
        fixture.detectChanges();
        expect(results()).toBeTruthy();
        expect(api.resultsPage).toHaveBeenCalledTimes(2);
        c.select(profile.id);
        fixture.detectChanges();
        expect(results()).toBeTruthy();
        expect(api.resultsPage).toHaveBeenCalledTimes(3);
      } finally {
        fixture.destroy();
        localStorage.removeItem('gaps2.audio-profile.["plex","Manual"]');
      }
    }));

    it('uses the latest view and fresh snapshot after an exclusion or cleanup, including failed writes', () => {
      const profile = { id: 'pending', name: 'Pending', kind, libraries: ['Library'], schedule: null,
        minimum: 1, multilingual: false, required: [], preferred: null, exclusions: {} };
      const state = (snapshotId: string) => ({ profile, snapshotId, result: { settings: profile, rows: [] } });
      const update = new Subject<unknown>();
      const refresh = new Subject<unknown>();
      const cleanup = new Subject<unknown>();
      const api = {
        profiles: () => of({ profiles: [profile], languages: [] }),
        status: jasmine.createSpy().and.returnValues(of(state('old')), refresh, of(state('new'))),
        exclude: () => update,
        cleanOrphans: () => cleanup,
        resultsPage: jasmine.createSpy().and.returnValue(of({
          groups: [], codes: [], page: 1, total: 130, count: 132, scopes: {},
        })),
      };
      TestBed.configureTestingModule({
        imports: [AudioAnalysisComponent],
        providers: [
          provideRouter([]),
          { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Pending', libraries: [] }) } },
          { provide: AudioAnalysisService, useValue: api },
          { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
        ],
      });
      const fixture = TestBed.createComponent(AudioAnalysisComponent);
      const c = fixture.componentInstance;
      try {
        c.pendingCollection = { key: 'item/1', exclude: true, message: 'Confirm' };
        c.confirmCollection();
        c.setGrouped(false);
        c.showExclusions = true;
        update.next({});
        c.filters.query = 'Summer';
        c.changeFilters();
        c.loadMoreCards();
        expect(c.busy).toBeTrue();
        expect(api.resultsPage).toHaveBeenCalledTimes(1);
        refresh.next(state('new'));
        expect(c.busy).toBeFalse();
        expect(api.resultsPage).toHaveBeenCalledTimes(2);
        expect(api.resultsPage.calls.mostRecent().args[2]).toEqual(jasmine.objectContaining({
          snapshotId: 'new', excluded: true, filters: jasmine.objectContaining({ query: 'Summer' }),
        }));
        c.cleanOrphans('revision');
        c.showExclusions = false;
        expect(api.resultsPage).toHaveBeenCalledTimes(2);
        cleanup.error({ status: 409 });
        expect(c.busy).toBeFalse();
        expect(c.error).toBe('cleanup.changed');
        expect(api.resultsPage).toHaveBeenCalledTimes(3);
        expect(api.resultsPage.calls.mostRecent().args[2].excluded).toBeFalse();
      } finally {
        fixture.destroy();
        localStorage.removeItem('gaps2.audio-profile.["plex","Pending"]');
        localStorage.removeItem('gaps2.audio-filters.pending');
      }
    });

    it('discards late filters, keeps independent pages and prevents duplicate card requests', () => {
      const profile = { id: 'paged', name: 'Movies', kind, libraries: ['Movies'], schedule: null,
        minimum: 1, multilingual: false, required: [], preferred: null, exclusions: {} };
      const queries: { page: number; excluded: boolean; snapshotId: string }[] = [];
      const replies: Subject<unknown>[] = [];
      const api = {
        profiles: () => of({ profiles: [profile], languages: [] }),
        status: () => of({ profile, snapshotId: 'generation', result: { settings: profile, rows: [] } }),
        resultsPage: (_source: string, _id: string, query: typeof queries[number]) => {
          queries.push(query);
          const result = new Subject<unknown>();
          replies.push(result);
          return result;
        },
      };
      TestBed.configureTestingModule({
        imports: [AudioAnalysisComponent],
        providers: [
          provideRouter([]),
          { provide: ActiveServerService, useValue: { getActive: () => of({ source: 'plex', server: 'Paged', libraries: [] }) } },
          { provide: AudioAnalysisService, useValue: api },
          { provide: PreferencesService, useValue: { load: () => of({ defaultLibrary: '' }) } },
        ],
      });
      const fixture = TestBed.createComponent(AudioAnalysisComponent);
      const c = fixture.componentInstance;
      const respond = (page: number) => replies.at(-1)!.next({ groups: [], codes: [], page, total: 130, count: 132 });
      try {
        if (kind === 'tv') {
          const season = { key: 'show/1/season/0', number: 0, rows: [], count: 100 };
          replies[0].next({ groups: [{ key: 'series', seasons: [season], rows: [], shown: 100 }], codes: [], page: 1, total: 1 });
          const group = c.results.groups[0];
          c.toggleSeason(group, group.seasons[0]);
          c.moreTv(group, group.seasons[0]);
          expect(queries.length).toBe(2);
          expect(queries[1]).toEqual(jasmine.objectContaining({ season: 0, offset: 0, kind: 'tv' }));
          const slow = replies[1];
          c.setGrouped(false);
          expect(c.pageGroups).toEqual([]);
          expect(c.needsChildren(group)).toBeFalse();
          c.moreTv(group);
          expect(queries.length).toBe(3);
          slow.next({ rows: [{}], scopes: {} });
          expect(season.rows).toEqual([]);
        }
        c.filters.query = 'Summer';
        c.changeFilters();
        respond(1);
        replies[0].next({ total: 0 });
        expect(c.totalGroups).toBe(130);
        c.goToPage(3, document.createElement('div'));
        respond(3);
        c.showExclusions = true;
        expect(queries.at(-1)!.excluded).toBeTrue();
        respond(1);
        c.showExclusions = false;
        expect(queries.at(-1)!.page).toBe(3);
        respond(3);
        c.setDisplay('cards');
        respond(1);
        const before = queries.length;
        c.loadMoreCards();
        c.loadMoreCards();
        expect(queries.length).toBe(before + 1);
        expect(queries.at(-1)!.snapshotId).toBe('generation');
        expect(queries.at(-1)!.page).toBe(2);
      } finally {
        fixture.destroy();
        localStorage.removeItem('gaps2.audio-profile.["plex","Paged"]');
        localStorage.removeItem('gaps2.audio-filters.paged');
        localStorage.removeItem('gaps2.audio-layout.paged');
      }
    });
  });
}
