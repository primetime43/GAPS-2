import { TestBed } from '@angular/core/testing';
import { I18nService } from '../../services/i18n.service';
import { CardLoaderComponent } from './card-loader.component';

describe('CardLoaderComponent server pages', () => {
  it('shows local progress, then an accurate failure and a manual action', () => {
    TestBed.configureTestingModule({ imports: [CardLoaderComponent] });
    const fixture = TestBed.createComponent(CardLoaderComponent);
    spyOn(IntersectionObserver.prototype, 'observe');
    const host: HTMLElement = fixture.nativeElement;
    const more = jasmine.createSpy();
    fixture.componentInstance.more.subscribe(more);
    fixture.componentRef.setInput('state', 'loading');
    fixture.detectChanges();
    expect(host.querySelector('[role=status] .spinner-border')).not.toBeNull();
    expect(host.querySelector('button')).toBeNull();
    fixture.componentRef.setInput('state', 'failed');
    fixture.detectChanges();
    expect(host.textContent).toContain('Could not load more results.');
    expect(host.textContent).not.toContain('3 attempts');
    TestBed.inject(I18nService).use('fr');
    fixture.componentRef.setInput('state', 'exhausted');
    fixture.detectChanges();
    expect(host.querySelector('.spinner-border')).toBeNull();
    expect(host.textContent).toContain('Chargement impossible après 3 essais.');
    expect(host.textContent).toContain('Afficher plus');
    host.querySelector('button')!.click();
    expect(more).toHaveBeenCalledTimes(1);
    TestBed.inject(I18nService).use('en');
  });

  function loader(page: number) {
    TestBed.configureTestingModule({ imports: [CardLoaderComponent] })
      .overrideComponent(CardLoaderComponent, { set: { template: '' } });
    const fixture = TestBed.createComponent(CardLoaderComponent);
    fixture.componentRef.setInput('page', page);
    const more = jasmine.createSpy('more');
    fixture.componentInstance.more.subscribe(more);
    spyOn(IntersectionObserver.prototype, 'observe');
    fixture.detectChanges();
    const box = spyOn(fixture.nativeElement, 'getBoundingClientRect')
      .and.returnValue(new DOMRect(0, 10, 100, 20));
    const frame = spyOn(window, 'requestAnimationFrame').and.returnValue(42);
    spyOnProperty(window, 'scrollY').and.returnValue(document.documentElement.scrollHeight);
    return { fixture, more, frame, box };
  }

  it('checks a visible server sentinel once per frame when re-entry was missed', () => {
    const { frame, more, box } = loader(2);
    window.dispatchEvent(new Event('scroll'));
    window.dispatchEvent(new Event('scroll'));
    expect(frame).toHaveBeenCalledTimes(1);
    frame.calls.mostRecent().args[0](0);
    expect(more).toHaveBeenCalledTimes(1);
    box.and.returnValue(new DOMRect(0, -200, 100, 20));
    window.dispatchEvent(new Event('scroll'));
    frame.calls.mostRecent().args[0](1);
    expect(more).toHaveBeenCalledTimes(1);
  });

  it('cancels the pending check when leaving the result', () => {
    const { fixture, frame } = loader(1);
    const cancel = spyOn(window, 'cancelAnimationFrame');
    window.dispatchEvent(new Event('scroll'));
    fixture.destroy();
    expect(cancel).toHaveBeenCalledWith(42);
    frame.calls.reset();
    window.dispatchEvent(new Event('scroll'));
    expect(frame).not.toHaveBeenCalled();
  });

  it('lets a failed page wait for an explicit retry even at the document end', () => {
    const { fixture, frame, more } = loader(1);
    fixture.componentRef.setInput('automatic', false);
    fixture.detectChanges();
    window.dispatchEvent(new Event('scroll'));
    frame.calls.mostRecent().args[0](0);
    expect(more).not.toHaveBeenCalled();
    fixture.componentInstance.more.emit();
    expect(more).toHaveBeenCalledTimes(1);
  });

  it('leaves local and nested loaders on the observer path', () => {
    const { box } = loader(0);
    window.dispatchEvent(new Event('scroll'));
    expect(box).not.toHaveBeenCalled();
  });
});
