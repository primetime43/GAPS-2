import { TestBed } from '@angular/core/testing';
import { ConfirmModalComponent } from './confirm-modal.component';

describe('ConfirmModalComponent', () => {
  function open() {
    const fixture = TestBed.createComponent(ConfirmModalComponent);
    const component = fixture.componentInstance;
    const confirmed = spyOn(component.confirmed, 'emit');
    const cancelled = spyOn(component.cancelled, 'emit');
    component.visible = true;
    fixture.detectChanges();
    const dialog: HTMLDialogElement = fixture.nativeElement.querySelector('dialog');
    return { dialog, confirmed, cancelled };
  }

  it('focuses cancel and dismisses a native cancel request without confirming', () => {
    const { dialog, confirmed, cancelled } = open();
    expect(dialog.open).toBeTrue();
    expect(document.activeElement).toBe(dialog.querySelector('.btn-cancel'));
    dialog.dispatchEvent(new Event('cancel'));
    expect(dialog.open).toBeFalse();
    expect(cancelled).toHaveBeenCalledTimes(1);
    expect(confirmed).not.toHaveBeenCalled();
  });

  it('confirms once and closes without cancelling', () => {
    const { dialog, confirmed, cancelled } = open();
    dialog.querySelector<HTMLButtonElement>('.btn-confirm')!.click();
    expect(dialog.open).toBeFalse();
    expect(confirmed).toHaveBeenCalledTimes(1);
    expect(cancelled).not.toHaveBeenCalled();
  });
});
