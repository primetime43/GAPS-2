import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { of } from 'rxjs';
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
  it('returns to issues only when a collection is reopened after explicitly showing all movies', () => {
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
      fixture.componentInstance.setResultsView('issues');
      fixture.detectChanges();
      const page: HTMLElement = fixture.nativeElement;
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
  });
});
