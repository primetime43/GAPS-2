import { Component, input, output } from '@angular/core';
import { RouterLink } from '@angular/router';
import { TranslatePipe } from '../../pipes/translate.pipe';

@Component({
  selector: 'app-missing-tabs',
  imports: [RouterLink, TranslatePipe],
  template: `
    <nav class="btn-group btn-group-sm segmented-control mb-3" [attr.aria-label]="'discovery.mediaType' | translate">
      @for (tab of tabs; track tab.type) {
        @if (active() === 'episodes') {
          <a class="btn btn-outline-secondary" routerLink="/recommended" [queryParams]="{ type: tab.type }">
            {{ tab.label | translate }}
          </a>
        } @else {
          <button type="button" class="btn" [class.btn-primary]="active() === tab.type"
                  [class.btn-outline-secondary]="active() !== tab.type" [attr.aria-pressed]="active() === tab.type"
                  [disabled]="disabled()" (click)="mediaChange.emit(tab.type)">{{ tab.label | translate }}</button>
        }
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
  readonly mediaChange = output<'movie' | 'tv'>();
  readonly tabs = [
    { type: 'movie', label: 'discovery.movies' },
    { type: 'tv', label: 'discovery.tvShows' },
  ] as const;
}
