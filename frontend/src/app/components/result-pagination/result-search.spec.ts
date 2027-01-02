import { fakeAsync, tick } from '@angular/core/testing';
import { defer, of, Subject, switchMap } from 'rxjs';
import { ResultSearch } from './result-search';

describe('Result search requests', () => {
  it('sends an isolated query earlier and commits a paste or Enter only once', fakeAsync(() => {
    const search = new ResultSearch();
    const field = document.createElement('input');
    const send = jasmine.createSpy();
    const read = () => of(1).pipe(search.wait(true)).subscribe(send);
    field.oninput = event => search.commit(event);
    field.onkeydown = event => search.commit(event);
    read();
    tick(89);
    expect(send).not.toHaveBeenCalled();
    tick(1);
    expect(send).toHaveBeenCalledTimes(1);
    read();
    field.dispatchEvent(new InputEvent('input', { inputType: 'insertFromPaste' }));
    expect(send).toHaveBeenCalledTimes(2);
    read();
    field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', isComposing: true }));
    expect(send).toHaveBeenCalledTimes(2);
    field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    expect(send).toHaveBeenCalledTimes(3);
    tick(500);
    expect(send).toHaveBeenCalledTimes(3);
  }));

  it('coalesces typing, ignores stale replies and clears without waiting', fakeAsync(() => {
    const search = new ResultSearch();
    const text = new Subject<string>();
    const slow = new Subject<string>();
    const sent: string[] = [];
    const received: string[] = [];
    const sub = text.pipe(switchMap(query => defer(() => {
      sent.push(query);
      return query === 'a' ? slow : of(query);
    }).pipe(search.wait(!!query)))).subscribe(value => received.push(value));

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
