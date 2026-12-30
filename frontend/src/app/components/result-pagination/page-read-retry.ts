import { defer, finalize, MonoTypeOperatorFunction, retry, tap, timer } from 'rxjs';

export type PageReadState = 'idle' | 'loading' | 'failed' | 'exhausted';

// Each list owns its feedback, including nested seasons and collections.
export class PageRead {
  state: PageReadState = 'idle';

  track<T>(append = true): MonoTypeOperatorFunction<T> {
    return source => defer(() => {
      this.state = append ? 'loading' : 'idle';
      if (!append) return source;

      let retries = 0;
      return source.pipe(
        retry({
          count: 2,
          delay: (error, attempt) => {
            if (![0, 408, 500, 502, 503, 504].includes(error?.status)) throw error;
            retries = attempt;
            return timer(attempt * 500);
          },
        }),
        tap({ error: error => {
          // A stale snapshot is handled by the parent's refresh request.
          if (error?.status !== 409) this.state = retries === 2 ? 'exhausted' : 'failed';
        } }),
        finalize(() => {
          if (this.state === 'loading') this.state = 'idle';
        }),
      );
    });
  }
}
