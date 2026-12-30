import { AfterViewInit, Component, ElementRef, inject, input, NgZone, OnDestroy, output } from '@angular/core';
import { TranslatePipe } from '../../pipes/translate.pipe';

export const CARD_BATCH_SIZE = 60;

@Component({
  selector: 'app-card-loader',
  imports: [TranslatePipe],
  host: { class: 'd-block text-center my-3' },
  template: `
    <button type="button" class="btn btn-outline-light btn-sm" (click)="more.emit()">
      {{ 'common.showMore' | translate }}
    </button>
  `,
})
export class CardLoaderComponent implements AfterViewInit, OnDestroy {
  readonly page = input(0);
  readonly automatic = input(true);
  readonly more = output<void>();
  private readonly host = inject(ElementRef<HTMLElement>);
  private readonly zone = inject(NgZone);
  private observer?: IntersectionObserver;

  private frame?: number;
  private readonly onScroll = () => {
    if (!this.page() || this.frame !== undefined) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = undefined;
      // WebKit can coalesce the exit and re-entry of a sentinel moved by
      // the previous response. Check only a real scroll to the document end.
      const doc = document.documentElement;
      if (!this.automatic() || window.scrollY + window.innerHeight < doc.scrollHeight - 2) return;
      const rect = this.host.nativeElement.getBoundingClientRect();
      if (rect.height && rect.top < window.innerHeight && rect.bottom > 0) {
        this.zone.run(() => this.more.emit());
      }
    });
  };

  ngAfterViewInit(): void {
    if (this.page()) {
      this.zone.runOutsideAngular(() => window.addEventListener('scroll', this.onScroll, { passive: true }));
    }
    if (typeof IntersectionObserver === 'undefined') return;
    this.observer = new IntersectionObserver(entries => {
      if (this.automatic() && entries.some(entry => entry.isIntersecting)) {
        this.zone.run(() => this.more.emit());
      }
    }, { rootMargin: '600px' });
    this.observer.observe(this.host.nativeElement);
  }

  ngOnDestroy(): void {
    window.removeEventListener('scroll', this.onScroll);
    if (this.frame !== undefined) cancelAnimationFrame(this.frame);
    this.observer?.disconnect();
  }
}
