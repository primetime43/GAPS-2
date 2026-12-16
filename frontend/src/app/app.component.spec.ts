import { TestBed } from '@angular/core/testing';
import { AppComponent } from './app.component';
import { Component } from '@angular/core';
import { RouterTestingModule } from '@angular/router/testing';
import { I18nService } from './services/i18n.service';
import { PreferencesService, DEFAULT_PREFERENCES } from './services/preferences.service';
import { of } from 'rxjs';

@Component({ selector: 'app-header', template: '', standalone: false })
class MockHeaderComponent {}

describe('AppComponent', () => {
  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [RouterTestingModule],
      declarations: [AppComponent, MockHeaderComponent],
      providers: [
        { provide: I18nService, useValue: jasmine.createSpyObj('I18nService', ['use']) },
        { provide: PreferencesService, useValue: { load: () => of(DEFAULT_PREFERENCES) } },
      ],
    }).compileComponents();
  });

  it('should create the app', () => {
    const fixture = TestBed.createComponent(AppComponent);
    expect(fixture.componentInstance).toBeTruthy();
  });

  it('should have title GAPS-2', () => {
    const fixture = TestBed.createComponent(AppComponent);
    expect(fixture.componentInstance.title).toEqual('GAPS-2');
  });

  it('should render app-header and router-outlet', () => {
    const fixture = TestBed.createComponent(AppComponent);
    fixture.detectChanges();
    const el = fixture.nativeElement as HTMLElement;
    expect(el.querySelector('app-header')).toBeTruthy();
    expect(el.querySelector('router-outlet')).toBeTruthy();
  });
});
