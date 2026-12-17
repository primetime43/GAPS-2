import { NgModule } from '@angular/core';
import { RouterModule, Routes } from '@angular/router';

import { RecommendedComponent } from './components/recommended/recommended.component';
import { ActorsComponent } from './components/actors/actors.component';
import { SimilarComponent } from './components/similar/similar.component';
import { LogsComponent } from './components/logs/logs.component';
import { ScanHistoryComponent } from './components/scan-history/scan-history.component';
import { TvCompletenessComponent } from './components/tv-completeness/tv-completeness.component';
import { IndexComponent } from './index/index.component';

//Settings
import { EmbySettingsComponent } from './components/settings/emby-settings/emby-settings.component';
import { TmdbSettingsComponent } from './components/settings/tmdb-settings/tmdb-settings.component';
import { ImdbSettingsComponent } from './components/settings/imdb-settings/imdb-settings.component';
import { PlexSettingsComponent } from './components/settings/plex-settings/plex-settings.component';
import { JellyfinSettingsComponent } from './components/settings/jellyfin-settings/jellyfin-settings.component';
import { UserPreferencesSettingsComponent } from './components/settings/user-preferences-settings/user-preferences-settings.component';
import { ScheduleSettingsComponent } from './components/settings/schedule-settings/schedule-settings.component';
import { NotificationSettingsComponent } from './components/settings/notification-settings/notification-settings.component';
import { RadarrSettingsComponent } from './components/settings/radarr-settings/radarr-settings.component';
import { SonarrSettingsComponent } from './components/settings/sonarr-settings/sonarr-settings.component';
import { TvdbSettingsComponent } from './components/settings/tvdb-settings/tvdb-settings.component';
import { SettingsComponent } from './components/settings/settings.component';
import { UpdateSettingsComponent } from './components/settings/update-settings/update-settings.component';

const routes: Routes = [
  { path: '', component: IndexComponent },
  { path: 'recommended', component: RecommendedComponent, data: { reuse: true } },
  { path: 'tv-completeness', component: TvCompletenessComponent },
  { path: 'audio-languages', loadComponent: () => import('./components/audio-analysis/audio-analysis.component')
    .then(module => module.AudioAnalysisComponent) },
  { path: 'similar', component: SimilarComponent },
  { path: 'actors', component: ActorsComponent, data: { reuse: true } },
  { path: 'about', loadComponent: () => import('./components/about/about.component').then(module => module.AboutComponent) },
  { path: 'logs', component: LogsComponent },
  { path: 'scan-history', component: ScanHistoryComponent },
  { path: 'settings', component: SettingsComponent, children: [
    { path: 'updates', component: UpdateSettingsComponent },
    { path: '', redirectTo: 'tmdb', pathMatch: 'full' },
    { path: 'tmdb', component: TmdbSettingsComponent },
    { path: 'imdb', component: ImdbSettingsComponent },
    { path: 'plex', component: PlexSettingsComponent },
    { path: 'jellyfin', component: JellyfinSettingsComponent },
    { path: 'emby', component: EmbySettingsComponent },
    { path: 'schedule', component: ScheduleSettingsComponent },
    { path: 'notifications', component: NotificationSettingsComponent },
    { path: 'radarr', component: RadarrSettingsComponent },
    { path: 'sonarr', component: SonarrSettingsComponent },
    { path: 'tvdb', component: TvdbSettingsComponent },
    { path: 'user-preferences', component: UserPreferencesSettingsComponent },
  ]},
  { path: '**', redirectTo: '/' }
];

@NgModule({
  imports: [RouterModule.forRoot(routes)],
  exports: [RouterModule]
})
export class AppRoutingModule { }
