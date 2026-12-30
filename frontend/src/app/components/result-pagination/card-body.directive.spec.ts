import { Component } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { By } from '@angular/platform-browser';
import { CardBodyDirective } from './card-body.directive';

@Component({
  imports: [CardBodyDirective],
  template: '<article><button *appCardBody="label">{{ title }}</button></article>',
})
class ListFixture {
  label: string | null = 'One';
  title = 'One';
}

describe('Long result lists', () => {
  it('reserves the row, restores current content and leaves focused or expanded items mounted', () => {
    const fixture = TestBed.createComponent(ListFixture);
    fixture.detectChanges();
    const host: HTMLElement = fixture.nativeElement.querySelector('article');
    const card = fixture.debugElement.queryAllNodes(By.directive(CardBodyDirective))[0].injector.get(CardBodyDirective);
    const move = (isIntersecting: boolean) => {
      card.update({ target: host, boundingClientRect: new DOMRect(0, 0, 200, 320), isIntersecting });
      fixture.detectChanges();
    };
    move(false);
    expect(host.querySelector('button')).toBeNull();
    expect(host.textContent).toContain('One');
    expect(host.style.height).toBe('320px');
    fixture.componentInstance.title = 'Updated';
    move(true);
    expect(host.style.height).toBe('');
    expect(host.querySelector('button')!.textContent).toBe('Updated');
    host.querySelector('button')!.focus();
    move(false);
    expect(host.contains(document.activeElement)).toBeTrue();
    host.querySelector('button')!.blur();
    move(false);
    fixture.componentInstance.label = null;
    fixture.detectChanges();
    move(false);
    expect(host.querySelector('button')).not.toBeNull();
  });
});
