import { Component, input } from '@angular/core';
import { TranslatePipe } from '../../pipes/translate.pipe';

@Component({
  selector: 'app-audio-setting-help',
  imports: [TranslatePipe],
  template: `
    <button type="button" class="help-button"
            [attr.aria-label]="'audio.helpLabel' | translate:{ setting: label() | translate }"
            [attr.aria-describedby]="helpId()" (click)="toggle()" (keydown.escape)="dismiss($event)">
      <span aria-hidden="true">?</span>
    </button>
    <span class="help-tooltip" role="tooltip" [id]="helpId()">{{ message() | translate }}</span>
  `,
  host: {
    '[class.help-open]': 'open',
    '[class.help-dismissed]': 'dismissed',
    '(mouseleave)': 'resetDismissal()',
    '(focusout)': 'resetOnBlur()',
  },
  styles: `
    :host {
      display: inline-flex;
      vertical-align: middle;
    }

    .help-button {
      display: inline-grid;
      place-items: center;
      min-width: 1.5rem;
      min-height: 1.5rem;
      padding: 0;
      color: #73e5c8;
      background: transparent;
      border: 1px solid #687672;
      border-radius: 50%;
      font-size: .85rem;
      line-height: 1;
    }

    .help-button:focus-visible {
      outline: 2px solid #73e5c8;
      outline-offset: 2px;
    }

    .help-tooltip {
      position: absolute;
      inset-block-start: 1.5rem;
      inset-inline-start: 0;
      z-index: 4;
      width: min(100%, 21rem);
      padding: .55rem .7rem;
      visibility: hidden;
      border: 1px solid #687672;
      border-radius: .375rem;
      background: #202525;
      color: #fff;
      box-shadow: 0 .35rem .75rem rgb(0 0 0 / .35);
      font-size: .875rem;
      font-weight: normal;
      line-height: 1.4;
    }

    :host(.help-open) .help-tooltip,
    :host(:not(.help-dismissed)) .help-button:focus-visible + .help-tooltip {
      visibility: visible;
    }

    @media (hover: hover) {
      :host(:not(.help-dismissed):hover) .help-tooltip {
        visibility: visible;
      }
    }
  `,
})
export class AudioSettingHelpComponent {
  readonly label = input.required<string>();
  readonly message = input.required<string>();
  readonly helpId = input.required<string>();
  open = false;
  dismissed = false;

  toggle(): void {
    this.open = !this.open;
    this.dismissed = !this.open;
  }

  dismiss(event: Event): void {
    event.stopPropagation();
    this.open = false;
    this.dismissed = true;
  }

  resetDismissal(): void {
    this.dismissed = false;
  }

  resetOnBlur(): void {
    this.open = false;
    this.resetDismissal();
  }
}
