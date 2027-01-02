import { ComponentFixture, TestBed } from '@angular/core/testing';
import { ScanProgressBarComponent } from './scan-progress-bar.component';

describe('ScanProgressBarComponent', () => {
  let fixture: ComponentFixture<ScanProgressBarComponent>;
  let bar: HTMLElement;

  beforeEach(() => {
    fixture = TestBed.createComponent(ScanProgressBarComponent);
    fixture.componentRef.setInput('label', 'Films');
    bar = fixture.nativeElement.querySelector('[role="progressbar"]');
  });

  function update(processed: number | undefined, total: number | null): HTMLElement {
    fixture.componentRef.setInput('processed', processed);
    fixture.componentRef.setInput('total', total);
    fixture.detectChanges();
    return bar.querySelector<HTMLElement>('.progress-bar-fill')!;
  }

  it('distinguishes a known zero from a phase without a total', () => {
    for (const total of [null, 0, -1, NaN]) {
      expect(update(0, total).classList.contains('progress-bar-striped')).toBeTrue();
      expect(bar.hasAttribute('aria-valuenow')).toBeFalse();
    }
    const fill = update(0, 100);
    expect(fill.classList.contains('progress-bar-striped')).toBeFalse();
    expect(fill.style.width).toBe('0%');
    expect(bar.getAttribute('aria-valuenow')).toBe('0');
    expect(bar.getAttribute('aria-label')).toBe('Films');
  });

  it('moves the waiting segment until a total is known, respecting reduced motion', () => {
    const fill = update(0, null);
    const animations = fill.getAnimations();
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) {
      expect(animations.length).toBe(0);
    } else {
      expect(animations.length).toBe(1);
      const animation = animations[0];
      if (!animation) return;
      animation.pause();
      animation.currentTime = 0;
      const start = getComputedStyle(fill).clipPath;
      animation.currentTime = Number(animation.effect!.getTiming().duration) / 2;
      expect(getComputedStyle(fill).clipPath).not.toBe(start);
    }
    const known = update(1, 4);
    expect(known.getAnimations().length).toBe(0);
    expect(bar.getAttribute('aria-valuenow')).toBe('25');
  });

  it('keeps fractional widths and clamps both ends of a reported count', () => {
    expect(update(1, 8).style.width).toBe('12.5%');
    expect(bar.getAttribute('aria-valuenow')).toBe('13');
    expect(update(-1, 8).style.width).toBe('0%');
    expect(update(9, 8).style.width).toBe('100%');
    expect(bar.getAttribute('aria-valuenow')).toBe('100');
  });

  it('starts a new phase without reusing the completed fill', () => {
    const previous = update(10, 10);
    update(undefined, 20);
    expect(bar.hasAttribute('aria-valuenow')).toBeFalse();
    expect(update(5, 20)).not.toBe(previous);
    expect(bar.getAttribute('aria-valuenow')).toBe('25');
  });
});
