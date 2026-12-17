import { Component, inject } from '@angular/core';
import { ActivatedRoute, Router } from '@angular/router';

@Component({
  selector: 'app-settings',
  templateUrl: './settings.component.html',
  styleUrls: ['./settings.component.scss'],
  standalone: false,
})
export class SettingsComponent {
  private readonly route = inject(ActivatedRoute);
  private readonly router = inject(Router);

  readonly sections = [
    { path: 'tmdb', label: 'TMDB' },
    { path: 'imdb', label: 'IMDb' },
    { path: 'tvdb', label: 'TheTVDB' },
    { path: 'plex', label: 'Plex' },
    { path: 'jellyfin', label: 'Jellyfin' },
    { path: 'emby', label: 'Emby' },
    { path: 'schedule', label: 'settings.schedule' },
    { path: 'notifications', label: 'settings.notifications' },
    { path: 'radarr', label: 'Radarr' },
    { path: 'sonarr', label: 'Sonarr' },
    { path: 'user-preferences', label: 'settings.userPreferences' },
    { path: 'updates', label: 'settings.updates' },
  ];

  get activeSection(): string | undefined {
    return this.route.firstChild?.snapshot.routeConfig?.path;
  }

  selectSection(path: string): void {
    void this.router.navigate([path], { relativeTo: this.route });
  }
}
