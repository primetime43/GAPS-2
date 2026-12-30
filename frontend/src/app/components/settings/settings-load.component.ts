import { Component, input, output } from '@angular/core';
import { Observable, tap } from 'rxjs';
import { TranslatePipe } from '../../pipes/translate.pipe';
import { ResultLoadingComponent } from '../result-pagination/result-loading.component';

// Keep editable defaults hidden until the first read succeeds. A later
// refresh of a connected server must leave the existing form in place.
export class SettingsLoad {
  ready = false;
  failed = false;

  read<T>(request: Observable<T>): Observable<T> {
    this.failed = false;
    return request.pipe(tap({
      next: () => { this.ready = true; },
      error: () => { this.failed = !this.ready; },
    }));
  }
}

@Component({
  selector: 'app-settings-load',
  imports: [ResultLoadingComponent, TranslatePipe],
  template: `
    @if (failed()) {
      <div class="alert alert-danger mt-3" role="alert">
        {{ 'settings.readFailed' | translate }}
        <button type="button" class="btn btn-sm btn-outline-light ms-2" (click)="retry.emit()">
          {{ 'common.retry' | translate }}
        </button>
      </div>
    } @else {
      <app-result-loading />
    }
  `,
})
export class SettingsLoadComponent {
  readonly failed = input.required<boolean>();
  readonly retry = output<void>();
}
