import { CommonModule } from '@angular/common';
import { SettingsLoadComponent } from '../settings-load.component';
import { ComponentFixture, TestBed, fakeAsync, tick } from '@angular/core/testing';
import { HttpClientTestingModule, HttpTestingController } from '@angular/common/http/testing';
import { ReactiveFormsModule } from '@angular/forms';
import { TmdbSettingsComponent } from './tmdb-settings.component';
import { environment } from '../../../../environments/environment';
import { TranslatePipe } from '../../../pipes/translate.pipe';

describe('TmdbSettingsComponent', () => {
  let component: TmdbSettingsComponent;
  let fixture: ComponentFixture<TmdbSettingsComponent>;
  let httpMock: HttpTestingController;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [CommonModule, HttpClientTestingModule, ReactiveFormsModule, TranslatePipe, SettingsLoadComponent],
      declarations: [TmdbSettingsComponent],
    }).compileComponents();

    fixture = TestBed.createComponent(TmdbSettingsComponent);
    component = fixture.componentInstance;
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('hides the empty form on slow reads and allows a failed read to be retried', () => {
    const root: HTMLElement = fixture.nativeElement;
    const url = `${environment.apiUrl}/tmdb/status`;
    fixture.detectChanges();
    expect(root.querySelector('[role="status"]')).toBeTruthy();
    expect(root.querySelector('input')).toBeNull();
    httpMock.expectOne(url).flush({}, { status: 503, statusText: 'Unavailable' });
    fixture.detectChanges();
    expect(root.querySelector('input')).toBeNull();
    root.querySelector<HTMLButtonElement>('[role="alert"] button')!.click();
    fixture.detectChanges();
    expect(root.querySelector('[role="status"]')).toBeTruthy();
    httpMock.expectOne(url).flush({ hasKey: true });
    fixture.detectChanges();
    expect(root.querySelector('input')).toBeTruthy();
    expect(root.querySelector('app-settings-load')).toBeNull();
    expect(component.hasKey).toBeTrue();
  });

  it('should create', () => {
    expect(component).toBeTruthy();
  });

  it('should load TMDB status on init without populating the saved credential', fakeAsync(() => {
    fixture.detectChanges();

    const req = httpMock.expectOne(`${environment.apiUrl}/tmdb/status`);
    req.flush({ hasKey: true });
    tick();

    expect(component.hasKey).toBeTrue();
    expect(component.tmdbForm.get('movieDbApiKey')?.value).toBe('');
  }));

  it('should show error when testing with empty key', fakeAsync(() => {
    fixture.detectChanges();
    httpMock.expectOne(`${environment.apiUrl}/tmdb/status`).flush({ hasKey: false });
    tick();

    component.testTmdbKey();

    expect(component.message).toBe('Please enter an API key first.');
    expect(component.messageType).toBe('error');
  }));

  it('should call test-key API and show success on valid key', fakeAsync(() => {
    fixture.detectChanges();
    httpMock.expectOne(`${environment.apiUrl}/tmdb/status`).flush({ hasKey: false });
    tick();

    component.tmdbForm.patchValue({ movieDbApiKey: 'valid-key' });
    component.testTmdbKey();
    expect(component.testing).toBeTrue();

    const req = httpMock.expectOne(`${environment.apiUrl}/tmdb/test-key`);
    expect(req.request.body).toEqual({ api_key: 'valid-key' });
    req.flush({ message: 'API key is working!' });
    tick();

    expect(component.testing).toBeFalse();
    expect(component.message).toBe('API key is working!');
    expect(component.messageType).toBe('success');
  }));

  it('should call save-key API and update hasKey on success', fakeAsync(() => {
    fixture.detectChanges();
    httpMock.expectOne(`${environment.apiUrl}/tmdb/status`).flush({ hasKey: false });
    tick();

    component.tmdbForm.patchValue({ movieDbApiKey: 'new-key' });
    component.saveTmdbKey();
    expect(component.saving).toBeTrue();

    const req = httpMock.expectOne(`${environment.apiUrl}/tmdb/save-key`);
    expect(req.request.body).toEqual({ key: 'new-key' });
    req.flush({ message: 'Saved!' });
    tick();

    expect(component.saving).toBeFalse();
    expect(component.hasKey).toBeTrue();
    expect(component.messageType).toBe('success');
  }));

  it('should handle save-key API error', fakeAsync(() => {
    fixture.detectChanges();
    httpMock.expectOne(`${environment.apiUrl}/tmdb/status`).flush({ hasKey: false });
    tick();

    component.tmdbForm.patchValue({ movieDbApiKey: 'bad-key' });
    component.saveTmdbKey();

    const req = httpMock.expectOne(`${environment.apiUrl}/tmdb/save-key`);
    req.flush({ error: 'Invalid key' }, { status: 400, statusText: 'Bad Request' });
    tick();

    expect(component.saving).toBeFalse();
    expect(component.messageType).toBe('error');
  }));
});
