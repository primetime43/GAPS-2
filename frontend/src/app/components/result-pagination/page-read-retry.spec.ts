import { fakeAsync, tick } from '@angular/core/testing';
import { defer, of, throwError } from 'rxjs';
import { PageRead } from './page-read-retry';

describe('Retrying infinite scroll reads', () => {
  let page: PageRead;
  beforeEach(() => page = new PageRead());

  it('recovers once on the third attempt without reporting an intermediate failure', fakeAsync(() => {
    let attempts = 0;
    const values: number[] = [];
    defer(() => ++attempts < 3 ? throwError(() => ({ status: 0 })) : of(60))
      .pipe(page.track()).subscribe(value => values.push(value));
    tick(499);
    expect(attempts).toBe(1);
    tick(1);
    expect(attempts).toBe(2);
    tick(999);
    expect(page.state).toBe('loading');
    expect(values).toEqual([]);
    tick(1);
    expect(values).toEqual([60]);
    expect(page.state).toBe('idle');
    tick(5000);
    expect(attempts).toBe(3);
  }));

  it('does not multiply server attempts or retry storage failures', fakeAsync(() => {
    for (const key of ['audio.error.busy', 'results.error.busy', 'audio.error.sqlite', 'results.error.disk']) {
      let requests = 0;
      defer(() => {
        requests++;
        return throwError(() => ({ status: key.endsWith('.busy') ? 503 : 500, error: { errorKey: key } }));
      }).pipe(page.track()).subscribe({ error: () => undefined });
      tick(5000);
      expect(requests).toBe(1);
      expect(page.state).toBe(key.endsWith('.busy') ? 'exhausted' : 'failed');
    }
  }));

  it('cancels the pending retry when the view changes', fakeAsync(() => {
    let attempts = 0;
    const sub = defer(() => {
      attempts++;
      return throwError(() => ({ status: 504 }));
    }).pipe(page.track()).subscribe();
    tick(200);
    sub.unsubscribe();
    expect(page.state).toBe('idle');
    tick(5000);
    expect(attempts).toBe(1);
  }));

  it('passes through permanent errors, snapshot conflicts and non-append failures immediately', fakeAsync(() => {
    for (const status of [400, 401, 403, 404, 409, 422, 429, 503]) {
      const error = { status };
      const report = jasmine.createSpy();
      throwError(() => error).pipe(page.track(status !== 503)).subscribe({ error: report });
      expect(report).toHaveBeenCalledOnceWith(error);
      expect(page.state).toBe(status === 409 || status === 503 ? 'idle' : 'failed');
    }
  }));

  it('keeps failure local to its list and starts a fresh cycle on manual retry', fakeAsync(() => {
    const other = new PageRead();
    const error = jasmine.createSpy();
    const failed = throwError(() => ({ status: 503 }));
    failed.pipe(page.track()).subscribe({ error });
    tick(1500);
    expect(error).toHaveBeenCalledTimes(1);
    expect(page.state).toBe('exhausted');
    expect(other.state).toBe('idle');
    failed.pipe(page.track()).subscribe({ error });
    expect(page.state).toBe('loading');
    tick(1500);
    expect(page.state).toBe('exhausted');
    expect(error).toHaveBeenCalledTimes(2);
    of(60).pipe(page.track()).subscribe();
    expect(page.state).toBe('idle');
  }));

  it('does not claim three attempts when the second response rejects the request', fakeAsync(() => {
    let attempts = 0;
    defer(() => throwError(() => ({ status: ++attempts === 1 ? 502 : 429 })))
      .pipe(page.track()).subscribe({ error: () => {} });
    tick(1500);
    expect(attempts).toBe(2);
    expect(page.state).toBe('failed');
  }));
});
