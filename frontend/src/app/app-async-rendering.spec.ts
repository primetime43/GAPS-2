import { provideLocationMocks } from '@angular/common/testing';
import { getPlatform, NgModule, NgModuleRef } from '@angular/core';
import { Observable, of } from 'rxjs';
import { AppModule } from './app.module';
import { UpdateSettingsComponent } from './components/settings/update-settings/update-settings.component';
import { UpdateService, UpdateStatus } from './services/update.service';

@NgModule({
  imports: [AppModule],
  bootstrap: [UpdateSettingsComponent],
  providers: [provideLocationMocks()],
})
class UpdatesRenderingModule {}

describe('Application async rendering', () => {
  it('renders the Updates response without a click or a manual change detection pass', async () => {
    const host = document.createElement('app-update-settings');
    document.body.append(host);
    let module: NgModuleRef<UpdatesRenderingModule> | undefined;
    try {
      let delivered!: () => void;
      const responseDelivered = new Promise<void>(resolve => delivered = resolve);
      const status: UpdateStatus = {
        build: { version: '2.11.0', commit: 'abc123', installType: 'docker', channel: 'stable' },
        updater: { available: true, reason: '', message: 'Updater ready for testing' },
      };
      const updates = {
        getReleases: () => of({ versions: [] }),
        getStatus: () => new Observable<UpdateStatus>(subscriber => {
          const task = setTimeout(() => {
            subscriber.next(status);
            subscriber.complete();
            delivered();
          });
          return () => clearTimeout(task);
        }),
      };
      module = await getPlatform()!.bootstrapModule(UpdatesRenderingModule, {
        applicationProviders: [{ provide: UpdateService, useValue: updates }],
      });
      await responseDelivered;
      expect(host.textContent).toContain('Updater ready for testing');
    } finally {
      module?.destroy();
      host.remove();
    }
  });
});
