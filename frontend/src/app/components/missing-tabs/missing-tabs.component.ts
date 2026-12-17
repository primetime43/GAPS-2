import { Component, input } from '@angular/core';
import { RouterLink } from '@angular/router';
import { TranslatePipe } from '../../pipes/translate.pipe';

@Component({
  selector: 'app-missing-tabs',
  imports: [RouterLink, TranslatePipe],
  template: `
    <nav class="btn-group btn-group-sm segmented-control mb-3" [attr.aria-label]="'discovery.mediaType' | translate">
      @for (tab of tabs; track tab.type) {
        <a class="btn" [routerLink]="disabled() ? null : '/recommended'" [queryParams]="{ type: tab.type }"
           [class.btn-primary]="active() === tab.type" [class.btn-outline-secondary]="active() !== tab.type"
           [class.disabled]="disabled()" [attr.aria-disabled]="disabled() ? 'true' : null"
           [attr.aria-current]="active() === tab.type ? 'page' : null">{{ tab.label | translate }}</a>
      }
      <a class="btn" routerLink="/tv-completeness" [class.btn-primary]="active() === 'episodes'"
         [class.btn-outline-secondary]="active() !== 'episodes'"
         [attr.aria-current]="active() === 'episodes' ? 'page' : null">{{ 'recommended.tvEpisodes' | translate }}</a>
    </nav>
  `,
})
export class MissingTabsComponent {
  readonly active = input.required<'movie' | 'tv' | 'episodes'>();
  readonly disabled = input(false);
  readonly tabs = [
    { type: 'movie', label: 'discovery.movies' },
    { type: 'tv', label: 'discovery.tvShows' },
  ] as const;
}
