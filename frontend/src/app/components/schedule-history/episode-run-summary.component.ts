import { DecimalPipe } from '@angular/common';
import { Component, input } from '@angular/core';
import { TranslatePipe } from '../../pipes/translate.pipe';
import { ScheduleLastRun } from '../../services/schedule.service';

@Component({
  selector: 'app-episode-run-summary',
  imports: [DecimalPipe, TranslatePipe],
  template: `
    @let result = run();
    @if (result.status === 'partial') {
      @let checked = result.checkedCount;
      @let unchecked = result.uncheckedCount;
      @if (checked != null && unchecked != null) {
        <span class="d-block">{{ 'scheduleHistory.episodeCoverage' | translate:{ checked: (checked | number)!, total: ((checked + unchecked) | number)! } }}</span>
      }
      <span class="d-block">
        @if (result.missing === 0) {
          {{ 'scheduleHistory.noIncompleteAmongVerified' | translate }}
        } @else {
          {{ 'scheduleHistory.incompleteAmongVerified' | translate:{ count: (result.missing | number)! } }}
        }
      </span>
      @if (unchecked != null) {
        <span class="d-block">{{ unchecked | number }} {{ (unchecked === 1 ? 'tvCompleteness.showCouldNotBeChecked' : 'tvCompleteness.showsCouldNotBeChecked') | translate }}</span>
      } @else if (result.message) {
        <span class="d-block">{{ result.message }}</span>
      }
    } @else {
      {{ result.missing | number }} {{ (result.missing === 1 ? 'tvCompleteness.incompleteTvShow' : 'tvCompleteness.incompleteTvShows') | translate }}
    }
  `,
})
export class EpisodeRunSummaryComponent {
  readonly run = input.required<ScheduleLastRun>();
}
