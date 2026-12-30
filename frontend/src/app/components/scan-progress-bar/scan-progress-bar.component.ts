import { Component, computed, input } from '@angular/core';

export function scanPercent(processed: number | null | undefined, total: number | null | undefined): number | null {
  if (total == null || total <= 0 || !Number.isFinite(total) ||
      processed == null || !Number.isFinite(processed)) return null;
  return Math.max(0, Math.min(100, processed / total * 100));
}

export function roundedScanPercent(percent: number | null): number | null {
  return percent === null ? null : percent === 100 ? 100 : Math.min(99, Math.round(percent));
}

@Component({
  selector: 'app-scan-progress-bar',
  template: `
    <div class="progress-bar-track" role="progressbar" [attr.aria-label]="label()"
         aria-valuemin="0" aria-valuemax="100" [attr.aria-valuenow]="roundedPercent()">
      @if (percent() === null) {
        <div class="progress-bar-fill progress-bar-striped"></div>
      } @else {
        <div class="progress-bar-fill" [style.width.%]="percent()"></div>
      }
    </div>
  `,
  styles: `
    :host { display: block; width: 100%; }

    .progress-bar-track {
      height: 8px;
      background: #444;
      border-radius: 4px;
      overflow: hidden;
    }

    .progress-bar-fill {
      height: 100%;
      background-color: #00bc8c;
      border-radius: 4px;
    }

    .progress-bar-striped {
      background-size: 1rem 1rem;
      clip-path: inset(0 34% round 4px);
      /* Keep the animation and its keyframes in the same scope for Angular. */
      animation: waiting 1.65s ease-in-out infinite alternate;
    }

    @keyframes waiting {
      from { clip-path: inset(0 68% 0 0 round 4px); }
      to { clip-path: inset(0 0 0 68% round 4px); }
    }

    @media (prefers-reduced-motion: reduce) {
      .progress-bar-striped { animation: none; }
    }

    @media (prefers-reduced-motion: no-preference) {
      .progress-bar-fill:not(.progress-bar-striped) { transition: width 0.3s ease; }
    }
  `,
})
export class ScanProgressBarComponent {
  readonly label = input.required<string>();
  readonly processed = input.required<number | null | undefined>();
  readonly total = input.required<number | null | undefined>();

  readonly percent = computed(() => scanPercent(this.processed(), this.total()));
  readonly roundedPercent = computed(() => roundedScanPercent(this.percent()));
}
