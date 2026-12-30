import { Component, input } from '@angular/core';
import { TranslatePipe } from '../../pipes/translate.pipe';

@Component({
  selector: 'app-result-loading',
  imports: [TranslatePipe],
  template: `
    <div class="result-loading" [class.over-results]="overResults()" role="status" aria-busy="true">
      <span class="spinner-border spinner-border-sm" aria-hidden="true"></span>
      {{ 'common.loading' | translate }}
    </div>
  `,
  styles: `
    .result-loading {
      display: flex;
      align-items: center;
      gap: .625rem;
      padding: .75rem 1rem;
      margin-block: 1rem;
      border-radius: .375rem;
      background: #2b3035;
      color: #e3e7ed;
      font-size: .875rem;
      pointer-events: none;
    }

    .spinner-border { color: #58d4bd; }

    /* A refresh keeps the rows and both pagers exactly where they are. */
    .over-results {
      position: fixed;
      z-index: 1020;
      inset-inline-start: 50%;
      transform: translateX(-50%);
      bottom: calc(1rem + env(safe-area-inset-bottom));
      margin: 0;
      border: 1px solid #68747c;
      box-shadow: 0 .25rem .75rem #0005;
    }
  `,
})
export class ResultLoadingComponent {
  readonly overResults = input(false);
}
