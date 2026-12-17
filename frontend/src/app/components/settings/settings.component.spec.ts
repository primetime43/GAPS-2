import { Component } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { FormsModule } from '@angular/forms';
import { Router } from '@angular/router';
import { RouterTestingHarness, RouterTestingModule } from '@angular/router/testing';
import { SettingsComponent } from './settings.component';
import { TranslatePipe } from '../../pipes/translate.pipe';

@Component({ template: 'Settings content' })
class TestSettingsSectionComponent {}

describe('SettingsComponent', () => {
  let component: SettingsComponent;
  let fixture: ComponentFixture<SettingsComponent>;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [
        FormsModule,
        RouterTestingModule.withRoutes([
          {
            path: 'settings',
            component: SettingsComponent,
            children: [
              { path: '', redirectTo: 'tmdb', pathMatch: 'full' },
              { path: 'tmdb', component: TestSettingsSectionComponent },
              { path: 'plex', component: TestSettingsSectionComponent },
            ],
          },
        ]),
        TranslatePipe,
      ],
      declarations: [SettingsComponent],
    }).compileComponents();

    fixture = TestBed.createComponent(SettingsComponent);
    component = fixture.componentInstance;
    fixture.detectChanges();
  });

  it('should create', () => {
    expect(component).toBeTruthy();
  });

  it('should contain a router-outlet for child settings routes', () => {
    const el = fixture.nativeElement as HTMLElement;
    expect(el.querySelector('router-outlet')).toBeTruthy();
  });

  it('selects the active section on direct links and default redirects', async () => {
    const harness = await RouterTestingHarness.create('/settings/plex');
    const page = harness.routeNativeElement!;
    const picker = page.querySelector<HTMLSelectElement>('#settings-section')!;
    expect(picker.value).toBe('plex');
    expect(page.querySelector('a[aria-current="page"]')?.getAttribute('href')).toBe('/settings/plex');

    await harness.navigateByUrl('/settings');
    expect(picker.value).toBe('tmdb');
  });

  it('navigates to the selected section using the picker', async () => {
    const harness = await RouterTestingHarness.create('/settings/tmdb');
    const picker = harness.routeNativeElement!.querySelector<HTMLSelectElement>('#settings-section')!;
    picker.value = 'plex';
    picker.dispatchEvent(new Event('change'));
    await harness.fixture.whenStable();
    harness.detectChanges();

    expect(TestBed.inject(Router).url).toBe('/settings/plex');
    expect(picker.value).toBe('plex');
  });
});
