import { DecimalPipe } from '@angular/common';
import { Component, computed, input, output } from '@angular/core';
import { TranslatePipe } from '../../pipes/translate.pipe';
import { roundedScanPercent, scanPercent, ScanProgressBarComponent } from '../scan-progress-bar/scan-progress-bar.component';

@Component({
  selector: 'app-scan-action',
  imports: [TranslatePipe],
  template: `
    @if (running()) {
      <button type="button" class="btn btn-outline-danger" (click)="stop.emit()" [disabled]="stopping() || stopDisabled()">
        {{ (stopping() ? 'scan.stopping' : 'scan.stop') | translate }}
      </button>
    } @else {
      <button type="button" class="btn btn-primary" [disabled]="disabled()" (click)="start.emit()"
              [attr.title]="help() || null" [attr.aria-describedby]="help() ? 'scan-action-help' : null">
        {{ label() | translate }}
      </button>
      @if (help()) { <span id="scan-action-help" class="visually-hidden">{{ help() }}</span> }
    }
  `,
  styles: `
    :host { display: block; min-width: 0; max-width: 100%; }
    :host([library-actions]) { margin-top: 1.625rem; }
    @media (max-width: 767px) { :host([library-actions]) { margin-top: 0; } }
    .btn { min-width: min(100%, 10.25rem); max-width: 100%; min-height: 2.5rem; overflow-wrap: anywhere; }
    .btn-outline-danger { --bs-btn-color: #ff858d; --bs-btn-border-color: #ec6571; }
    @media (max-width: 767px) { .btn { width: 100%; min-height: 44px; } }
  `,
})
export class ScanActionComponent {
  readonly label = input('scan.start');
  readonly help = input('');
  readonly running = input(false);
  readonly stopping = input(false);
  readonly disabled = input(false);
  readonly stopDisabled = input(false);
  readonly start = output<void>();
  readonly stop = output<void>();
}

@Component({
  selector: 'app-scan-panel',
  imports: [DecimalPipe, TranslatePipe, ScanProgressBarComponent],
  templateUrl: './scan-panel.component.html',
  styleUrl: './scan-panel.component.scss',
})
export class ScanPanelComponent {
  readonly running = input(false);
  readonly phase = input('');
  readonly processed = input<number | null | undefined>();
  readonly total = input<number | null | undefined>();
  readonly percent = computed(() => roundedScanPercent(scanPercent(this.processed(), this.total())));
  readonly unit = input('');
  readonly refreshing = input(false);
  readonly refreshDisabled = input(false);
  readonly refresh = output<void>();
}
