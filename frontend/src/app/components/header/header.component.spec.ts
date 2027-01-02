import { ComponentFixture, TestBed } from '@angular/core/testing';
import { Router } from '@angular/router';
import { RouterTestingModule } from '@angular/router/testing';
import { HeaderComponent } from './header.component';
import { TranslatePipe } from '../../pipes/translate.pipe';

describe('HeaderComponent', () => {
  let component: HeaderComponent;
  let fixture: ComponentFixture<HeaderComponent>;
  let element: HTMLElement;
  let menu: HTMLUListElement;
  let toggle: HTMLButtonElement;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [
        RouterTestingModule.withRoutes([
          { path: '', component: HeaderComponent },
          { path: 'settings/plex', component: HeaderComponent },
          { path: 'tv-completeness', component: HeaderComponent },
        ]),
        TranslatePipe,
      ],
      declarations: [HeaderComponent],
    }).compileComponents();

    fixture = TestBed.createComponent(HeaderComponent);
    component = fixture.componentInstance;
    fixture.detectChanges();
    element = fixture.nativeElement;
    menu = element.querySelector<HTMLUListElement>('#primary-navigation')!;
    toggle = element.querySelector<HTMLButtonElement>('.nav-toggle')!;
  });

  it('should create', () => {
    expect(component).toBeTruthy();
  });

  it('should render the primary navigation links', () => {
    const el = fixture.nativeElement as HTMLElement;
    const linkTexts = Array.from(el.querySelectorAll('a.nav-link'))
      .map(a => a.textContent?.trim());

    expect(linkTexts.some(t => t?.includes('Dashboard'))).toBeTrue();
    expect(linkTexts.some(t => t?.includes('Missing'))).toBeTrue();
    expect(linkTexts.some(t => t?.includes('Similar'))).toBeTrue();
    expect(linkTexts.some(t => t?.includes('Settings'))).toBeTrue();
    expect(linkTexts.some(t => t?.includes('Logs'))).toBeTrue();
    expect(linkTexts.some(t => t?.includes('About'))).toBeTrue();
  });

  it('should render the logo image linking to home', () => {
    const logoLink = element.querySelector('a.nav-logo');
    expect(logoLink?.getAttribute('href')).toBe('/');
    expect(logoLink?.querySelector('img[src*="final-gaps"]')).toBeTruthy();
  });

  it('toggles the mobile menu and dismisses it when clicking outside', () => {
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    toggle.click();
    fixture.detectChanges();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(menu.classList.contains('is-open')).toBeTrue();

    menu.click();
    fixture.detectChanges();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');

    document.body.click();
    fixture.detectChanges();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(menu.classList.contains('is-open')).toBeFalse();

    toggle.click();
    toggle.click();
    fixture.detectChanges();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
  });

  it('closes the mobile menu when selecting the current route', async () => {
    await TestBed.inject(Router).navigateByUrl('/');
    toggle.click();
    fixture.detectChanges();
    menu.querySelector<HTMLAnchorElement>('a[href="/"]')!.click();
    fixture.detectChanges();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
  });

  it('dismisses the menu with Escape and returns focus to the toggle', () => {
    toggle.click();
    fixture.detectChanges();
    const focus = spyOn(toggle, 'focus');
    menu.querySelector('a')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    fixture.detectChanges();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(focus).toHaveBeenCalled();
  });

  it('marks the navigation section active on a nested route', async () => {
    await TestBed.inject(Router).navigateByUrl('/settings/plex');
    await fixture.whenStable();
    fixture.detectChanges();
    const active = Array.from(menu.querySelectorAll('a.active'));
    expect(active.map(link => link.getAttribute('href'))).toEqual(['/settings']);
    expect(active[0]?.getAttribute('aria-current')).toBe('page');
  });

  it('marks Missing active when viewing TV episodes', async () => {
    await TestBed.inject(Router).navigateByUrl('/tv-completeness');
    fixture.detectChanges();
    expect(menu.querySelector('a.active')?.getAttribute('href')).toBe('/tv-completeness');
    sessionStorage.removeItem('gaps-last-missing');
  });
});
