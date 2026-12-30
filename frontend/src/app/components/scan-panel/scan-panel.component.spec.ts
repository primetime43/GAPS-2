import { TestBed } from '@angular/core/testing';
import { ScanActionComponent, ScanPanelComponent } from './scan-panel.component';

describe('Shared scan controls', () => {
  it('only emits an idle refresh and blocks a second request', () => {
    const fixture = TestBed.createComponent(ScanPanelComponent);
    const refresh = jasmine.createSpy();
    fixture.componentInstance.refresh.subscribe(refresh);
    fixture.detectChanges();
    const button: HTMLButtonElement = fixture.nativeElement.querySelector('.refresh');
    expect(button.getAttribute('aria-label')).toBeTruthy();
    button.click();
    fixture.componentRef.setInput('refreshing', true);
    fixture.detectChanges();
    button.click();
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(button.querySelector('.spinner-border')).toBeTruthy();
  });

  it('uses the same percentage as the accessible bar and hides the idle command while running', () => {
    const fixture = TestBed.createComponent(ScanPanelComponent);
    fixture.componentRef.setInput('running', true);
    fixture.componentRef.setInput('phase', 'Checking');
    fixture.componentRef.setInput('processed', 0);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.refresh')).toBeNull();
    expect(fixture.nativeElement.querySelector('.quantity')).toBeNull();
    fixture.componentRef.setInput('total', 3);
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('0 %');
    fixture.componentRef.setInput('processed', 2);
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('67 %');
    expect(fixture.nativeElement.querySelector('[role=progressbar]').getAttribute('aria-valuenow')).toBe('67');
  });

  it('holds back 100% until the last item and prioritises the stopping message', () => {
    const fixture = TestBed.createComponent(ScanPanelComponent);
    fixture.componentRef.setInput('running', true);
    fixture.componentRef.setInput('total', 10000);
    fixture.componentRef.setInput('processed', 9999);
    fixture.detectChanges();
    const bar = fixture.nativeElement.querySelector('[role=progressbar]');
    const info = fixture.nativeElement.querySelector('.info');
    expect(bar.getAttribute('aria-valuenow')).toBe('99');
    expect(info.textContent.trim()).toBe('');
    fixture.componentRef.setInput('processed', 10000);
    fixture.detectChanges();
    expect(bar.getAttribute('aria-valuenow')).toBe('100');
    expect(info.textContent).toContain('Finishing this step');
    fixture.componentRef.setInput('stopping', true);
    fixture.detectChanges();
    expect(info.textContent).not.toContain('Finishing this step');
    expect(info.textContent.trim()).toBeTruthy();
    expect(fixture.nativeElement.querySelector('.refresh')).toBeNull();
  });

  it('checks long background visits only once and never during a scan', () => {
    const fixture = TestBed.createComponent(ScanPanelComponent);
    const hidden = spyOnProperty(document, 'hidden').and.returnValue(true);
    const now = spyOn(Date, 'now').and.returnValue(0);
    const resume = jasmine.createSpy();
    fixture.componentInstance.resume.subscribe(resume);
    const change = () => fixture.componentInstance.visibilityChanged();
    change();
    now.and.returnValue(30000);
    hidden.and.returnValue(false);
    change();
    change();
    expect(resume).toHaveBeenCalledTimes(1);
    hidden.and.returnValue(true);
    change();
    fixture.componentRef.setInput('running', true);
    now.and.returnValue(90000);
    hidden.and.returnValue(false);
    change();
    expect(resume).toHaveBeenCalledTimes(1);
  });

  it('routes a single primary action and locks it while stopping', () => {
    const fixture = TestBed.createComponent(ScanActionComponent);
    const start = jasmine.createSpy(), stop = jasmine.createSpy();
    fixture.componentInstance.start.subscribe(start);
    fixture.componentInstance.stop.subscribe(stop);
    const click = () => { fixture.detectChanges(); fixture.nativeElement.querySelector('button').click(); };
    click();
    fixture.componentRef.setInput('running', true);
    click();
    fixture.componentRef.setInput('stopping', true);
    click();
    expect(start).toHaveBeenCalledTimes(1);
    expect(stop).toHaveBeenCalledTimes(1);
  });
});
