import { Component, ElementRef, ViewChild } from '@angular/core';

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

  closeOnOutsideClick(target: Node): void {
    if (this.menuOpen && !this.menuToggle.nativeElement.contains(target) && !this.menu.nativeElement.contains(target)) {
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
