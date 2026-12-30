import { MonoTypeOperatorFunction, race, Subject, switchMap, take, timer } from 'rxjs';

// Keep the delay in the same subscription as the HTTP read. Replacing the
// query cancels either phase immediately, including when a filter is cleared.
export class ResultSearch {
  private lastInput = -Infinity;
  private readonly submit = new Subject<void>();

  // The host receives the input after ngModel has queued the new query.
  // A paste, a cut or Enter commits it without a second HTTP request.
  commit(event: Event): void {
    if (!(event.target instanceof HTMLInputElement)) return;
    if (event instanceof KeyboardEvent && !event.isComposing && event.key === 'Enter'
        || event instanceof InputEvent && ['insertFromPaste', 'deleteByCut'].includes(event.inputType)) {
      this.submit.next();
    }
  }

  wait<T>(typing: boolean): MonoTypeOperatorFunction<T> {
    const now = Date.now();
    const delay = now - this.lastInput < 250 ? 120 : 90;
    this.lastInput = typing ? now : -Infinity;
    return source => typing
      ? race(timer(delay), this.submit).pipe(take(1), switchMap(() => source))
      : source;
  }
}
