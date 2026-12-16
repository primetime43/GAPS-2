import { Component, OnInit, inject } from '@angular/core';
import { I18nService } from './services/i18n.service';
import { PreferencesService } from './services/preferences.service';
import { catchError, of, take } from 'rxjs';

@Component({
    selector: 'app-root',
    templateUrl: './app.component.html',
    styleUrls: ['./app.component.scss'],
    standalone: false
})
export class AppComponent implements OnInit {
  title = 'GAPS-2';
  private readonly i18n = inject(I18nService);
  private readonly preferences = inject(PreferencesService);

  ngOnInit(): void {
    this.preferences.load().pipe(take(1), catchError(() => of(null))).subscribe((prefs) => {
      this.i18n.use(prefs?.language || 'en');
    });
  }
}
