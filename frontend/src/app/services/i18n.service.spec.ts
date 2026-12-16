import { TestBed } from '@angular/core/testing';
import { I18nService } from './i18n.service';

describe('I18nService', () => {
  let service: I18nService;

  beforeEach(() => {
    TestBed.configureTestingModule({});
    service = TestBed.inject(I18nService);
  });

  it('uses the French value for a semantic key and exposes missing keys', () => {
    service.use('fr');

    expect(service.translate('nav.dashboard')).toBe('Tableau de bord');
    expect(service.translate('missing.key')).toBe('missing.key');
    expect(document.documentElement.lang).toBe('fr');
  });

  it('uses English interface fallback for metadata-only languages', () => {
    service.use('de');
    expect(service.translate('nav.dashboard')).toBe('Dashboard');
    expect(document.documentElement.lang).toBe('en');
  });
});
