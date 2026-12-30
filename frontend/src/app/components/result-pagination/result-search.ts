import { MonoTypeOperatorFunction, switchMap, timer } from 'rxjs';

// Keep the delay in the same subscription as the HTTP read. Replacing the
// query cancels either phase immediately, including when a filter is cleared.
export function waitForSearch<T>(typing: boolean): MonoTypeOperatorFunction<T> {
  return source => typing ? timer(120).pipe(switchMap(() => source)) : source;
}
