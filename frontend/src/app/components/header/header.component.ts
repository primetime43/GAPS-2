import { Component, ElementRef, ViewChild, inject } from '@angular/core';
import { Router } from '@angular/router';

@Component({
  selector: 'app-header',
  templateUrl: './header.component.html',
  styleUrls: ['./header.component.scss'],
  standalone: false,
  host: {
    '(document:click)': 'closeOnOutsideClick($event.target)',
  },
})
export class HeaderComponent {
  private readonly router = inject(Router);
  @ViewChild('menuToggle') private menuToggle!: ElementRef<HTMLButtonElement>;
  @ViewChild('menu') private menu!: ElementRef<HTMLUListElement>;

  readonly links = [
    { path: '/', icon: 'speedometer2', label: 'nav.dashboard' },
    { path: '/recommended', icon: 'collection-fill', label: 'discovery.view.missing' },
    { path: '/audio-languages', icon: 'soundwave', label: 'nav.audio' },
    { path: '/actors', icon: 'person-fill', label: 'nav.actors' },
    { path: '/similar', icon: 'heart-fill', label: 'nav.similar' },
    { path: '/settings', icon: 'gear', label: 'nav.settings' },
    { path: '/logs', icon: 'list-ul', label: 'nav.logs' },
    { path: '/about', icon: 'info-circle', label: 'nav.about' },
  ];
  menuOpen = false;

  isActive(path: string): boolean {
    const options = { paths: path === '/settings' ? 'subset' : 'exact', queryParams: 'ignored',
      fragment: 'ignored', matrixParams: 'ignored' } as const;
    return this.router.isActive(path, options)
      || (path === '/recommended' && this.router.isActive('/tv-completeness', options));
  }

  closeOnOutsideClick(target: EventTarget | null): void {
    if (this.menuOpen && target instanceof Node && !this.menuToggle.nativeElement.contains(target) && !this.menu.nativeElement.contains(target)) {
      this.menuOpen = false;
    }
  }

  dismissMenu(): void {
    if (this.menuOpen) {
      this.menuOpen = false;
      this.menuToggle.nativeElement.focus();
    }
  }
}
