import { ScheduleHistoryComponent } from './components/schedule-history/schedule-history.component';
import { DiscoveryHeaderComponent } from './components/discovery-header/discovery-header.component';
import { NgModule, provideZoneChangeDetection } from '@angular/core';
import { BrowserModule } from '@angular/platform-browser';
import { ReactiveFormsModule } from '@angular/forms';
import { FormsModule } from '@angular/forms';


import { AppRoutingModule } from './app-routing.module';
import { AppComponent } from './app.component';
import { ScanControlsComponent } from './components/scan-controls/scan-controls.component';
import { ScanActionComponent, ScanPanelComponent } from './components/scan-panel/scan-panel.component';

import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http';
import { RouteReuseStrategy } from '@angular/router';
import { ReusableRouteStrategy } from './reusable-route.strategy';
import { HeaderComponent } from './components/header/header.component';
import { RecommendedComponent } from './components/recommended/recommended.component';
import { MissingTabsComponent } from './components/missing-tabs/missing-tabs.component';
import { CardLoaderComponent } from './components/result-pagination/card-loader.component';
import { ResultPaginationComponent } from './components/result-pagination/result-pagination.component';
import { SettingsLoadComponent } from './components/settings/settings-load.component';
import { ResultLoadingComponent } from './components/result-pagination/result-loading.component';
import { ActorsComponent } from './components/actors/actors.component';
import { SimilarComponent } from './components/similar/similar.component';
import { IndexComponent } from './index/index.component';
import { PlexSettingsComponent } from './components/settings/plex-settings/plex-settings.component';
import { JellyfinSettingsComponent } from './components/settings/jellyfin-settings/jellyfin-settings.component';
import { EmbySettingsComponent } from './components/settings/emby-settings/emby-settings.component';
import { UserPreferencesSettingsComponent } from './components/settings/user-preferences-settings/user-preferences-settings.component';
import { TmdbSettingsComponent } from './components/settings/tmdb-settings/tmdb-settings.component';
import { ImdbSettingsComponent } from './components/settings/imdb-settings/imdb-settings.component';
import { SettingsComponent } from './components/settings/settings.component';
import { ScheduleSettingsComponent } from './components/settings/schedule-settings/schedule-settings.component';
import { NotificationSettingsComponent } from './components/settings/notification-settings/notification-settings.component';
import { RadarrSettingsComponent } from './components/settings/radarr-settings/radarr-settings.component';
import { SonarrSettingsComponent } from './components/settings/sonarr-settings/sonarr-settings.component';
import { TvdbSettingsComponent } from './components/settings/tvdb-settings/tvdb-settings.component';
import { ConfirmModalComponent } from './components/confirm-modal/confirm-modal.component';
import { ScanHistoryComponent } from './components/scan-history/scan-history.component';
import { LogsComponent } from './components/logs/logs.component';
import { CompactNumberPipe } from './pipes/compact-number.pipe';
import { UpdateSettingsComponent } from './components/settings/update-settings/update-settings.component';
import { TranslatePipe } from './pipes/translate.pipe';
import { EpisodeRunSummaryComponent } from './components/schedule-history/episode-run-summary.component';

@NgModule({ declarations: [
        AppComponent,
        HeaderComponent,
        ScanHistoryComponent,
        RecommendedComponent,
        ActorsComponent,
        SimilarComponent,
        IndexComponent,
        PlexSettingsComponent,
        JellyfinSettingsComponent,
        EmbySettingsComponent,
        UserPreferencesSettingsComponent,
        TmdbSettingsComponent,
        ImdbSettingsComponent,
        ScheduleSettingsComponent,
        NotificationSettingsComponent,
        RadarrSettingsComponent,
        SonarrSettingsComponent,
        TvdbSettingsComponent,
        SettingsComponent,
        LogsComponent,
        CompactNumberPipe,
        UpdateSettingsComponent
    ],
    bootstrap: [AppComponent], imports: [ConfirmModalComponent, ScheduleHistoryComponent, EpisodeRunSummaryComponent, DiscoveryHeaderComponent, MissingTabsComponent,
        SettingsLoadComponent, ScanActionComponent, ScanPanelComponent,
        ResultPaginationComponent, ResultLoadingComponent, CardLoaderComponent, BrowserModule, ScanControlsComponent, TranslatePipe,
        AppRoutingModule,
        ReactiveFormsModule,
        FormsModule], providers: [
        // Existing views update their bindings from HTTP subscriptions and timers.
        provideZoneChangeDetection(),
        provideHttpClient(withInterceptorsFromDi()),
        { provide: RouteReuseStrategy, useClass: ReusableRouteStrategy },
    ] })
export class AppModule { }
