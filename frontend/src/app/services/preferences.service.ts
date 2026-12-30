import { Injectable } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable } from 'rxjs';
import { environment } from '../../environments/environment';
import type { GapSortKey, RatingSource, SortDirection } from './gap-view.service';

export type MissingSortKey = GapSortKey | 'missingCount';

/** Remembered Missing-view display filters (persisted as opaque UI state,
 * separate from the scan-affecting hideOwned/hideFuture defaults). */
export interface MissingFilters {
  view: 'all' | 'owned' | 'missing';
  // Older saved preferences may still contain the removed popularity sort.
  sortBy: MissingSortKey | 'popularity';
  sortDirection?: SortDirection;
  genreFilter: number | null;
  showFuture: boolean;
  minRating?: number;
  minVoteCount?: number;
}

export interface UserPreferences {
  defaultLibrary: string;
  moviesPerPage: number;
  hideOwnedByDefault: boolean;
  hideFutureReleasesByDefault: boolean;
  language: string;
  tvMetadataProvider: 'tvdb' | 'tmdb';
  orphanCleanup?: 'manual' | 'automatic';
  posterPrefetch: boolean;
  imageCacheEnabled: boolean;
  mediaServerTimeout: number;
  qualityFilterEnabled: boolean;
  minRating: number;
  minVoteCount: number;
  externalLinkProvider: 'tmdb' | 'imdb';
  actorTvLinkProvider: 'tvdb' | 'imdb';
  showImdbRatings: boolean;
  showTmdbRatings: boolean;
  ratingSource: RatingSource;
  missingFilters: MissingFilters | null;
}

/**
 * Single frontend source of truth for preference defaults. Mirrors the backend
 * `DEFAULTS` in `backend/app/blueprints/preferences.py` — keep the two in sync
 * when adding a preference. Spread it (`{ ...DEFAULT_PREFERENCES }`) for a fresh
 * mutable copy.
 */
export const DEFAULT_PREFERENCES: UserPreferences = {
  defaultLibrary: '',
  moviesPerPage: 50,
  hideOwnedByDefault: false,
  hideFutureReleasesByDefault: false,
  language: 'en',
  tvMetadataProvider: 'tvdb',
  orphanCleanup: 'manual',
  posterPrefetch: false,
  imageCacheEnabled: false,
  mediaServerTimeout: 30,
  qualityFilterEnabled: false,
  minRating: 0,
  minVoteCount: 0,
  externalLinkProvider: 'tmdb',
  actorTvLinkProvider: 'tvdb',
  showImdbRatings: false,
  showTmdbRatings: true,
  ratingSource: 'tmdb',
  missingFilters: null,
};

@Injectable({
  providedIn: 'root'
})
export class PreferencesService {

  constructor(private http: HttpClient) {}

  load(): Observable<UserPreferences> {
    return this.http.get<UserPreferences>(`${environment.apiUrl}/preferences`);
  }

  save(prefs: Partial<UserPreferences>): Observable<UserPreferences> {
    return this.http.post<UserPreferences>(`${environment.apiUrl}/preferences`, prefs);
  }
}
