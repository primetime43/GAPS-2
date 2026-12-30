import { TestBed } from '@angular/core/testing';
import { ResultLoadingComponent } from './result-loading.component';

describe('ResultLoadingComponent', () => {
  it('keeps a single busy status for both first load and refresh', () => {
    const fixture = TestBed.createComponent(ResultLoadingComponent);
    const host: HTMLElement = fixture.nativeElement;
    for (const overResults of [false, true]) {
      fixture.componentRef.setInput('overResults', overResults);
      fixture.detectChanges();
      const indicators = host.querySelectorAll('.result-loading[role=status][aria-busy=true]');
      expect(indicators.length).toBe(1);
      expect(indicators[0].classList.contains('over-results')).toBe(overResults);
      expect(indicators[0].textContent?.trim()).toBeTruthy();
    }
  });
});
