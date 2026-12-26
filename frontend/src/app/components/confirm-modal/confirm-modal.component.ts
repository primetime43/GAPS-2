import { Component, ElementRef, EventEmitter, Input, Output, ViewChild } from '@angular/core';

@Component({
  selector: 'app-confirm-modal',
  templateUrl: './confirm-modal.component.html',
  styleUrls: ['./confirm-modal.component.scss'],
  standalone: true
})
export class ConfirmModalComponent {
  @Input() visible = false;
  @Input() title = 'Confirm';
  @Input() message = 'Are you sure?';
  @Input() confirmText = 'Continue';
  @Input() cancelText = 'Cancel';
  @Input() type: 'warning' | 'danger' | 'info' = 'warning';
  @Output() confirmed = new EventEmitter<void>();
  @Output() cancelled = new EventEmitter<void>();

  private dialog?: HTMLDialogElement;

  @ViewChild('dialog')
  set dialogRef(ref: ElementRef<HTMLDialogElement> | undefined) {
    this.dialog = ref?.nativeElement;
    this.dialog?.showModal();
  }

  onConfirm(): void {
    this.dialog?.close();
    this.confirmed.emit();
  }

  onCancel(): void {
    this.dialog?.close();
    this.cancelled.emit();
  }

  onBackdropClick(event: MouseEvent): void {
    if (event.target !== this.dialog || !this.dialog) return;
    const rect = this.dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom) {
      this.onCancel();
    }
  }
}
