import { AfterViewInit, Component, ElementRef, inject, NgZone, OnDestroy, output } from '@angular/core';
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
  readonly more = output<void>();
  private readonly host = inject(ElementRef<HTMLElement>);
  private readonly zone = inject(NgZone);
  private observer?: IntersectionObserver;

  ngAfterViewInit(): void {
    if (typeof IntersectionObserver === 'undefined') return;
    this.observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        this.zone.run(() => this.more.emit());
      }
    }, { rootMargin: '600px' });
    this.observer.observe(this.host.nativeElement);
  }

  ngOnDestroy(): void {
    this.observer?.disconnect();
  }
}
