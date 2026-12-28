import { Component, computed, input, output } from '@angular/core';
import { TranslatePipe } from '../../pipes/translate.pipe';

@Component({
  selector: 'app-result-pagination',
  imports: [TranslatePipe],
  template: `
    @if (lastPage() > 1 || (showSinglePage() && total() > 0)) {
      <nav class="d-flex flex-wrap justify-content-end align-items-center gap-2" [attr.aria-label]="'pagination.results' | translate">
        <span class="text-muted small" aria-live="polite">
          {{ rangeLabel() | translate:{ first: firstEntry(), last: lastEntry(), total: total() } }}
        </span>
        <div class="btn-group btn-group-sm" data-bs-theme="dark" role="group" [attr.aria-label]="'pagination.controls' | translate">
          <button type="button" class="btn btn-outline-light" [title]="'pagination.first' | translate"
                  [attr.aria-label]="'pagination.first' | translate" [disabled]="page() === 1" (click)="pageChange.emit(1)">«</button>
          <button type="button" class="btn btn-outline-light" [title]="'pagination.previous' | translate"
                  [attr.aria-label]="'pagination.previous' | translate" [disabled]="page() === 1" (click)="pageChange.emit(page() - 1)">‹</button>
          <select #picker class="form-select form-select-sm dark-select page-picker" [attr.aria-label]="'pagination.goTo' | translate" [disabled]="lastPage() === 1"
                  (change)="pageChange.emit(+picker.value)">
            @for (number of pages(); track number) {
              <option [value]="number" [selected]="number === page()">{{ number }} / {{ lastPage() }}</option>
            }
          </select>
          <button type="button" class="btn btn-outline-light" [title]="'pagination.next' | translate"
                  [attr.aria-label]="'pagination.next' | translate" [disabled]="page() === lastPage()" (click)="pageChange.emit(page() + 1)">›</button>
          <button type="button" class="btn btn-outline-light" [title]="'pagination.last' | translate"
                  [attr.aria-label]="'pagination.last' | translate" [disabled]="page() === lastPage()" (click)="pageChange.emit(lastPage())">»</button>
        </div>
      </nav>
    }
  `,
  styles: `
    :host {
      display: block;
      min-width: 0;
      max-width: 100%;
      margin-inline-start: auto;
    }

    .btn {
      --bs-btn-border-color: #777;
      --bs-btn-disabled-border-color: #777;
    }

    .page-picker {
      background-color: var(--result-table-header);
      flex: 0 0 auto;
      width: auto;
      border-radius: 0;
    }
  `,
})
export class ResultPaginationComponent {
  readonly total = input.required<number>();
  readonly pageSize = input.required<number>();
  readonly page = input.required<number>();
  readonly rangeLabel = input('pagination.range');
  readonly showSinglePage = input(false);
  readonly pageChange = output<number>();
  readonly lastPage = computed(() => Math.max(1, Math.ceil(this.total() / this.pageSize())));
  readonly pages = computed(() => Array.from({ length: this.lastPage() }, (_, index) => index + 1));
  readonly firstEntry = computed(() => (this.page() - 1) * this.pageSize() + 1);
  readonly lastEntry = computed(() => Math.min(this.total(), this.page() * this.pageSize()));
}
