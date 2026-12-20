import { fakeAsync, flushMicrotasks, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { of, throwError } from 'rxjs';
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
      const view = page.querySelector<HTMLSelectElement>('#audio-view')!;
      view.value = 'issues';
      view.dispatchEvent(new Event('change'));
      fixture.detectChanges();
      const toggle = page.querySelector<HTMLButtonElement>('.audio-group-toggle')!;
      const rowCount = () => page.querySelectorAll('.audio-group-details .audio-item').length;
      toggle.click();
      fixture.detectChanges();
      expect(rowCount()).toBe(1);
      page.querySelector<HTMLButtonElement>('.audio-group-details button[aria-pressed]')!.click();
      fixture.detectChanges();
      expect(rowCount()).toBe(2);
      toggle.click();
      fixture.detectChanges();
      toggle.click();
      fixture.detectChanges();
      expect(rowCount()).toBe(1);
      expect(page.querySelector('.audio-group-details')?.textContent).toContain('Missing English');
      expect(page.querySelector('.audio-group-details')?.textContent).not.toContain('English available');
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

      const tabs = '[aria-labelledby="audio-results"] > .segmented-control';
      click(tabs + ' button:last-child');
      expect(page.querySelector('#audio-view')).toBeNull();
      const exclusionTable = page.querySelector<HTMLTableElement>('.audio-exclusion-table')!;
      expect(exclusionTable.textContent).toContain('Example Show · Season 1 · Excluded episode');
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
      click('.audio-exclusion-table button');
      expect(page.querySelector('.audio-exclusion-table')?.textContent).toContain('Excluded episode');
      click('.audio-exclusion-table button');
      expect(exclude).toHaveBeenCalledWith('emby', profile.id, 'item/2', false);
      expect(page.querySelector('.audio-exclusion-table')?.textContent).toContain('Legacy exclusion');
      expect(page.querySelector('.audio-exclusion-table')?.textContent).not.toContain('Excluded episode');
      click('.audio-exclusion-table button');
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
