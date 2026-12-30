import { fakeAsync, tick } from '@angular/core/testing';
import { defer, of, Subject, switchMap } from 'rxjs';
import { waitForSearch } from './result-search';

describe('Result search requests', () => {
  it('coalesces typing, ignores stale replies and clears without waiting', fakeAsync(() => {
    const text = new Subject<string>();
    const slow = new Subject<string>();
    const sent: string[] = [];
    const received: string[] = [];
    const sub = text.pipe(switchMap(query => defer(() => {
      sent.push(query);
      return query === 'a' ? slow : of(query);
    }).pipe(waitForSearch(!!query)))).subscribe(value => received.push(value));

    text.next('a');
    tick(120);
    text.next('ab');
    slow.next('stale');
    tick(70);
    text.next('abc');
    tick(119);
    expect(sent).toEqual(['a']);
    tick(1);
    expect(received).toEqual(['abc']);
    text.next('abcd');
    text.next('');
    expect(received).toEqual(['abc', '']);
    text.next('cancelled');
    sub.unsubscribe();
    tick(500);
    expect(sent).toEqual(['a', 'abc', '']);
  }));
});
