import { ComponentFixture, TestBed, fakeAsync, tick } from '@angular/core/testing';
import { HttpClientTestingModule, HttpTestingController } from '@angular/common/http/testing';
import { ActivatedRoute, convertToParamMap } from '@angular/router';
import { RouterTestingModule } from '@angular/router/testing';
import { CUSTOM_ELEMENTS_SCHEMA } from '@angular/core';
import { BehaviorSubject } from 'rxjs';
import { ScanHistoryComponent } from './scan-history.component';
import { ScanHistoryEntry } from '../../services/scan-history.service';
import { environment } from '../../../environments/environment';
import { TranslatePipe } from '../../pipes/translate.pipe';
import { I18nService } from '../../services/i18n.service';

describe('ScanHistoryComponent', () => {
  let component: ScanHistoryComponent;
  let fixture: ComponentFixture<ScanHistoryComponent>;
  let httpMock: HttpTestingController;
  let queryParamMap$: BehaviorSubject<ReturnType<typeof convertToParamMap>>;

  const exportableEntry: ScanHistoryEntry = {
    id: 'abc123',
    timestamp: '2026-05-20T10:00:00Z',
    mediaType: 'movie',
    libraries: ['Movies'],
    totalOwned: 50,
    missing: 5,
    status: 'success',
    trigger: 'manual',
    message: '',
    hasGaps: true,
  };

  const legacyEntry: ScanHistoryEntry = {
    // No id / hasGaps — pre-feature scan.
    timestamp: '2026-05-19T10:00:00Z',
    mediaType: 'movie',
    libraries: ['Movies'],
    totalOwned: 50,
    missing: 5,
    status: 'success',
    trigger: 'manual',
    message: '',
  };

  beforeEach(async () => {
    queryParamMap$ = new BehaviorSubject(convertToParamMap({}));
    await TestBed.configureTestingModule({
      imports: [HttpClientTestingModule, RouterTestingModule, TranslatePipe],
      declarations: [ScanHistoryComponent],
      providers: [
        { provide: ActivatedRoute, useValue: { queryParamMap: queryParamMap$.asObservable() } },
      ],
      schemas: [CUSTOM_ELEMENTS_SCHEMA],
    }).compileComponents();

    fixture = TestBed.createComponent(ScanHistoryComponent);
    component = fixture.componentInstance;
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('cancels a previous history request when the media filter changes', () => {
    fixture.detectChanges();
    const previous = httpMock.expectOne(`${environment.apiUrl}/scan-history?page=1&pageSize=10`);
    queryParamMap$.next(convertToParamMap({ type: 'tv' }));
    expect(previous.cancelled).toBeTrue();
    httpMock.expectOne(`${environment.apiUrl}/scan-history?mediaType=tv&page=1&pageSize=10`)
      .flush({ history: [], page: 1, total: 0, pageSize: 10, snapshotId: 'v1' });
    expect(component.entries).toEqual([]);
  });

  it('keeps export busy and blocks duplicate downloads until the workbook is built', fakeAsync(() => {
    const save = spyOn<any>(component, 'saveFile');
    component.exportRow(exportableEntry, 'xlsx');
    const req = httpMock.expectOne(`${environment.apiUrl}/scan-history/abc123?format=xlsx&language=en`);
    component.exportRow(exportableEntry, 'csv');
    httpMock.expectNone(r => r.url.includes('abc123'));
    expect(component.isExporting(exportableEntry, 'xlsx')).toBeTrue();
    req.flush(new Blob(['workbook']));
    expect(save).toHaveBeenCalledTimes(1);
    tick();
    expect(component.isExporting(exportableEntry, 'xlsx')).toBeFalse();
  }));

  it('loads history with no type filter by default', fakeAsync(() => {
    fixture.detectChanges();
    tick();

    const req = httpMock.expectOne(`${environment.apiUrl}/scan-history?page=1&pageSize=10`);
    expect(req.request.method).toBe('GET');
    req.flush({ history: [exportableEntry], page: 1, total: 1, pageSize: 10, snapshotId: 'v1' });

    expect(component.entries.length).toBe(1);
    expect(component.loading).toBeFalse();
    expect(component.mediaTypeFilter).toBe('all');
  }));

  it('applies the type filter from the query param', fakeAsync(() => {
    queryParamMap$.next(convertToParamMap({ type: 'tv' }));
    fixture.detectChanges();
    tick();

    const req = httpMock.expectOne(`${environment.apiUrl}/scan-history?mediaType=tv&page=1&pageSize=10`);
    req.flush({ history: [], page: 1, total: 0, pageSize: 10, snapshotId: 'v1' });

    expect(component.mediaTypeFilter).toBe('tv');
  }));

  it('shows an error message on failure', fakeAsync(() => {
    fixture.detectChanges();
    tick();

    const req = httpMock.expectOne(`${environment.apiUrl}/scan-history?page=1&pageSize=10`);
    req.flush({ error: 'kaboom' }, { status: 500, statusText: 'Server Error' });

    expect(component.error).toBe('kaboom');
    expect(component.loading).toBeFalse();
  }));

  it('canExport is true only for entries with id, hasGaps, and status=success', () => {
    expect(component.canExport(exportableEntry)).toBeTrue();
    expect(component.canExport(legacyEntry)).toBeFalse();
    expect(component.canExport({ ...exportableEntry, status: 'error' })).toBeFalse();
    expect(component.canExport({ ...exportableEntry, hasGaps: false })).toBeFalse();
  });

  it('export tooltip explains why legacy rows cannot export', () => {
    const msg = component.exportTooltip(legacyEntry, 'csv');
    expect(msg).toContain('re-run the scan');
  });

  it('downloads the selected export without requesting the full gaps JSON', fakeAsync(() => {
    fixture.detectChanges();
    tick();

    httpMock.expectOne(`${environment.apiUrl}/scan-history?page=1&pageSize=10`)
      .flush({ history: [exportableEntry], page: 1, total: 1, pageSize: 10, snapshotId: 'v1' });

    const save = spyOn<any>(component, 'saveFile');
    component.exportRow(exportableEntry, 'xlsx');
    const file = new Blob(['workbook']);
    const request = httpMock.expectOne(`${environment.apiUrl}/scan-history/abc123?format=xlsx&language=en`);
    expect(request.request.responseType).toBe('blob');
    request.flush(file);
    tick();
    expect(save).toHaveBeenCalledWith(exportableEntry, 'xlsx', file);
    expect(component.exportingFor[exportableEntry.id!]).toBeNull();
  }));

  it('passes the current language to the TMDB TV exporter', () => {
    const i18n = TestBed.inject(I18nService);
    i18n.use('fr');
    spyOn<any>(component, 'saveFile');
    component.exportRow({ ...exportableEntry, mediaType: 'tv', provider: 'tmdb' }, 'csv');
    httpMock.expectOne(`${environment.apiUrl}/scan-history/abc123?format=csv&language=fr`).flush(new Blob(['csv']));
    i18n.use('en');
  });

  it('records a row-level error when fetching gaps fails', fakeAsync(() => {
    fixture.detectChanges();
    tick();

    httpMock.expectOne(`${environment.apiUrl}/scan-history?page=1&pageSize=10`)
      .flush({ history: [exportableEntry], page: 1, total: 1, pageSize: 10, snapshotId: 'v1' });

    component.exportRow(exportableEntry, 'csv');
    tick();

    httpMock.expectOne(`${environment.apiUrl}/scan-history/abc123?format=csv&language=en`)
      .flush(new Blob(['{"error":"Scan history entry not found"}']), { status: 404, statusText: 'Not Found' });
    tick();

    expect(component.rowError[exportableEntry.id!]).toBe('Scan history entry not found');
    expect(component.exportingFor[exportableEntry.id!]).toBeNull();
  }));

  it('cancels superseded pages and uses the returned page after publication', () => {
    fixture.detectChanges();
    httpMock.expectOne(`${environment.apiUrl}/scan-history?page=1&pageSize=10`)
      .flush({ history: [exportableEntry], total: 32, page: 1, snapshotId: 'a' });
    component.load(2);
    const previous = httpMock.expectOne(`${environment.apiUrl}/scan-history?page=2&pageSize=10&snapshotId=a`);
    component.load(4);
    expect(previous.cancelled).toBeTrue();
    httpMock.expectOne(`${environment.apiUrl}/scan-history?page=4&pageSize=10&snapshotId=a`)
      .flush({ history: [legacyEntry], total: 33, page: 1, snapshotId: 'b' });
    expect(component.page).toBe(1);
    expect(component.total).toBe(33);
    expect(component.entries).toEqual([legacyEntry]);
  });

  it('does not fetch when the entry is not exportable', fakeAsync(() => {
    fixture.detectChanges();
    tick();

    httpMock.expectOne(`${environment.apiUrl}/scan-history?page=1&pageSize=10`)
      .flush({ history: [legacyEntry], page: 1, total: 1, pageSize: 10, snapshotId: 'v1' });

    component.exportRow(legacyEntry, 'csv');
    tick();

    // No HTTP call should be made.
    httpMock.verify();
  }));
});
