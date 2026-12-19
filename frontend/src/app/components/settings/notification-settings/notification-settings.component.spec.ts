import { of, throwError } from 'rxjs';
import { NotificationConfig, NotificationService } from '../../../services/notification.service';
import { NotificationSettingsComponent } from './notification-settings.component';

describe('NotificationSettingsComponent SMTP settings', () => {
  let notifications: jasmine.SpyObj<NotificationService>;
  let component: NotificationSettingsComponent;
  const email: NotificationConfig['email'] = {
    enabled: true,
    smtp_host: 'mail.test',
    smtp_port: 2525,
    smtp_security: 'starttls',
    username: '••••••',
    password: '••••••',
    from_addr: 'gaps@example.test',
    to_addr: 'recipient@example.test',
  };

  beforeEach(() => {
    notifications = jasmine.createSpyObj<NotificationService>('NotificationService', ['getConfig', 'saveConfig']);
    notifications.getConfig.and.returnValue(of({
      discord: { enabled: false, webhook_url: '' },
      telegram: { enabled: false, bot_token: '', chat_id: '' },
      email,
    }));
    component = new NotificationSettingsComponent(notifications);
    component.ngOnInit();
  });

  it('loads the saved mode, saves a changed mode with the custom port, and restores the masked password', () => {
    expect(component.emailSmtpSecurity).toBe('starttls');
    component.emailSmtpSecurity = 'tls';
    component.emailPassword = 'new-fixture-password';
    const savedEmail = { ...email, smtp_security: 'tls' as const };
    notifications.saveConfig.and.returnValue(of({ message: 'Saved', email: savedEmail }));

    component.saveEmail();

    expect(notifications.saveConfig).toHaveBeenCalledWith('email', { ...savedEmail, password: 'new-fixture-password' });
    expect(component.emailPassword).toBe('••••••');
    expect(component.saving['email']).toBeFalse();
  });

  it('shows the server validation message when SMTP settings cannot be saved', () => {
    notifications.saveConfig.and.returnValue(throwError(() => ({ error: { error: 'Re-enter the SMTP password.' } })));

    component.saveEmail();

    expect(component.messages['email']).toEqual({ text: 'Re-enter the SMTP password.', type: 'error' });
    expect(component.saving['email']).toBeFalse();
  });
});
