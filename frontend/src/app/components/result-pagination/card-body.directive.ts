import { Directive, Injectable, Input, NgZone, OnDestroy, TemplateRef, ViewContainerRef, inject } from '@angular/core';

// Keep the grid cells in document order. Only their expensive Angular views
// are released. One observer covers all six result lists and their subgroups.
@Injectable({ providedIn: 'root' })
class CardViewport {
  private readonly cards = new WeakMap<Element, CardBodyDirective>();
  private readonly zone = inject(NgZone);
  private observer?: IntersectionObserver;

  watch(host: HTMLElement, card: CardBodyDirective): void {
    if (typeof IntersectionObserver === 'undefined') return;
    this.cards.set(host, card);
    this.zone.runOutsideAngular(() => {
      this.observer ??= new IntersectionObserver(entries => {
        this.zone.run(() => {
          for (const entry of entries) this.cards.get(entry.target)?.update(entry);
        });
      }, { rootMargin: '1500px 0px' });
      this.observer.observe(host);
    });
  }

  forget(host: HTMLElement): void {
    this.observer?.unobserve(host);
    this.cards.delete(host);
  }
}

@Directive({ selector: '[appCardBody]' })
export class CardBodyDirective implements OnDestroy {
  private readonly template = inject(TemplateRef<unknown>);
  private readonly view = inject(ViewContainerRef);
  private readonly viewport = inject(CardViewport);
  private host?: HTMLElement;
  private placeholder?: HTMLElement;
  private label = '';

  @Input() set appCardBody(label: string | null) {
    if (this.host) this.viewport.forget(this.host);
    this.restore();
    this.label = label ?? '';
    this.host = this.label ? this.view.element.nativeElement.parentElement : undefined;
    if (this.host) this.viewport.watch(this.host, this);
  }

  update(entry: Pick<IntersectionObserverEntry, 'target' | 'isIntersecting' | 'boundingClientRect'>): void {
    const host = this.host;
    if (!host || entry.target !== host) return;
    if (entry.isIntersecting) {
      this.restore();
      return;
    }
    if (this.placeholder || !entry.boundingClientRect.height || host.contains(document.activeElement)) return;
    // Keep a searchable title and a focus target for keyboard navigation.
    const stub = document.createElement(host.tagName === 'TR' ? 'td' : 'span');
    stub.className = 'visually-hidden';
    stub.textContent = this.label;
    stub.tabIndex = 0;
    stub.addEventListener('focus', () => {
      this.restore();
      host.querySelector<HTMLElement>('button:not(:disabled), a[href]')?.focus();
    }, { once: true });
    host.style.height = entry.boundingClientRect.height + 'px';
    this.view.clear();
    this.placeholder = host.appendChild(stub);
  }

  private restore(): void {
    if (this.placeholder) {
      this.placeholder.remove();
      this.placeholder = undefined;
      this.host!.style.removeProperty('height');
    }
    if (!this.view.length) this.view.createEmbeddedView(this.template);
  }

  ngOnDestroy(): void {
    if (this.host) this.viewport.forget(this.host);
    this.placeholder?.remove();
  }
}
