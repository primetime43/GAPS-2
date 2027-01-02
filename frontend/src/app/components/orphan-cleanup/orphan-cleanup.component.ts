import { Component, input, output } from '@angular/core';
import { TranslatePipe } from '../../pipes/translate.pipe';
import { ConfirmModalComponent } from '../confirm-modal/confirm-modal.component';

export interface CleanupSelection {
  total: number;
  version: string;
  automatic: boolean;
}

@Component({
  selector: 'app-orphan-cleanup',
  imports: [TranslatePipe, ConfirmModalComponent],
  template: `
    @let current = selection();
    <div class="d-flex align-items-center gap-3 flex-wrap mb-2">
      <label><input type="checkbox" class="form-check-input" [checked]="only()"
                    (change)="toggle.emit(!only())"> {{ 'cleanup.only' | translate }} ({{ current?.total ?? 0 }})</label>
      <button type="button" class="btn btn-sm btn-outline-warning" [disabled]="disabled() || !current?.total"
              (click)="pending = current">{{ 'cleanup.action' | translate }} ({{ current?.total ?? 0 }})</button>
    </div>
    @if (pending && pending === current && !disabled()) {
      <app-confirm-modal [visible]="true" type="danger" [title]="'cleanup.action' | translate"
        [message]="'cleanup.confirm' | translate:{ count: pending.total, name: context() }"
        [confirmText]="'cleanup.action' | translate" [cancelText]="'common.cancel' | translate"
        (confirmed)="clean.emit(pending.version); pending = undefined" (cancelled)="pending = undefined"/>
    }
  `,
})
export class OrphanCleanupComponent {
  readonly selection = input<CleanupSelection>();
  readonly context = input.required<string>();
  readonly only = input(false);
  readonly disabled = input(false);
  readonly toggle = output<boolean>();
  readonly clean = output<string>();
  pending?: CleanupSelection;
}
