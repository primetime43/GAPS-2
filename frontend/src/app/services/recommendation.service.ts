import type { TvdbGap } from './tvdb.service';
import { Injectable } from '@angular/core';
import { HttpClient, HttpParams } from '@angular/common/http';
import { Observable } from 'rxjs';
import { map } from 'rxjs/operators';
import { environment } from '../../environments/environment';
import { CollectionGap } from '../models/recommendation.model';
import { Show } from '../models/show.model';
import { Movie } from '../models/movie.model';
import { ScanStatus } from '../models/scan-status.model';

export interface MovieSnapshot {
  snapshotId?: string;
  resultSize?: number;
  allOwned?: boolean;
}

export interface MoviePage {
  groups: { name: string; total: number; missing: number; eligible: boolean; gaps: (CollectionGap | TvdbGap)[] }[];
  seriesYears?: string[];
  seriesGroups?: string[];
  libraries: string[];
  genres: number[];
  page: number;
  missingCount: number;
  ownedCount: number;
  exclusionCount: number;
  ratingHiddenCount: number;
  resultEntryCount: number;
}

export interface ScanProgress extends MovieSnapshot {
  status: 'idle' | 'scanning' | 'done' | 'error' | 'cancelled';
  processed: number;
  total: number;
  current_movie: string;
  collections_found: number;
  gaps: CollectionGap[];
  total_owned: number;
  libraries: string[];
  completed_at: string | null;
  rating_filter_complete?: boolean;
  scan_warning?: string;
  error: string | null;
}

@Injectable({
  providedIn: 'root'
})
export class RecommendationService {

  constructor(private http: HttpClient) {}

  moviePage(query: object): Observable<MoviePage> {
    return this.http.post<MoviePage>(`${environment.apiUrl}/recommendations/results`, query);
  }

  movieAction(query: object): Observable<{ count: number; signature: string; shared: string[] }> {
    return this.http.post<{ count: number; signature: string; shared: string[] }>(
      `${environment.apiUrl}/recommendations/results`, query);
  }

  exportMovies(query: object): Observable<Blob> {
    return this.http.post(`${environment.apiUrl}/recommendations/results`, query, { responseType: 'blob' });
  }

  getGapsForMovie(
    movie: Movie,
    libraryName: string,
    showExisting: boolean,
    source: string = 'plex',
    additionalLibraries: string[] = []
  ): Observable<MovieSnapshot & { gaps: CollectionGap[] }> {
    let params = new HttpParams()
      .set('paged', 'true')
      .set('showExisting', showExisting.toString())
      .set('source', source);

    // Send all libraries to check ownership across
    const allLibs = [libraryName, ...additionalLibraries.filter(l => l !== libraryName)];
    for (const lib of allLibs) {
      params = params.append('libraryNames', lib);
    }

    if (movie.tmdbId) {
      params = params.set('movieId', movie.tmdbId.toString());
    }
    if (movie.imdbId) {
      params = params.set('imdbId', movie.imdbId);
    }
    if (movie.name) {
      params = params.set('title', movie.name);
    }
    if (movie.year) {
      params = params.set('year', movie.year.toString());
    }

    return this.http.get<{ gaps: CollectionGap[] }>(
      `${environment.apiUrl}/recommendations/movie`, { params }
    );
  }

  getSimilarMovies(
    tmdbId: number,
    libraryNames: string[],
    source: string = 'plex'
  ): Observable<CollectionGap[]> {
    let params = new HttpParams()
      .set('movieId', tmdbId.toString())
      .set('source', source);
    for (const libraryName of libraryNames) {
      params = params.append('libraryNames', libraryName);
    }
    return this.http.get<{ gaps: CollectionGap[] }>(
      environment.apiUrl + '/recommendations/similar',
      { params }
    ).pipe(map(res => res.gaps));
  }

  getSimilarShows(show: Show, libraryNames: string[], source = 'plex'): Observable<CollectionGap[]> {
    let params = new HttpParams().set('source', source);
    if (show.tmdbId) params = params.set('tmdbId', show.tmdbId);
    if (show.tvdbId) params = params.set('tvdbId', show.tvdbId);
    if (show.imdbId) params = params.set('imdbId', show.imdbId);
    for (const name of libraryNames) params = params.append('libraryNames', name);
    return this.http.get<{ gaps: CollectionGap[] }>(
      `${environment.apiUrl}/recommendations/similar/tv`, { params },
    ).pipe(map(res => res.gaps));
  }

  startScan(
    libraryNames: string[],
    showExisting: boolean,
    freshScan = false,
    source: string = 'plex',
    incremental = false
  ): Observable<{ status: string; total: number; mode: 'full' | 'incremental' }> {
    return this.http.post<{ status: string; total: number; mode: 'full' | 'incremental' }>(
      `${environment.apiUrl}/recommendations/scan`,
      { libraryNames, showExisting, freshScan, source, incremental }
    );
  }

  getScanProgress(completed = false): Observable<ScanProgress> {
    return this.http.get<ScanProgress>(
      `${environment.apiUrl}/recommendations/scan/progress`,
      { params: completed ? { completed: 'true', paged: 'true' } : { paged: 'true' } },
    );
  }

  getScanStatus(): Observable<ScanStatus> {
    return this.http.get<ScanStatus>(`${environment.apiUrl}/recommendations/scan/progress`, {
      params: { summary: 'true' },
    });
  }

  cancelScan(): Observable<{ cancelled: boolean }> {
    return this.http.post<{ cancelled: boolean }>(
      `${environment.apiUrl}/recommendations/scan/cancel`, {}
    );
  }

  getIgnored(): Observable<number[]> {
    return this.http.get<{ ignored: number[] }>(
      `${environment.apiUrl}/recommendations/ignored`
    ).pipe(map(res => res.ignored));
  }

  addIgnored(tmdbId: number): Observable<any> {
    return this.http.post(`${environment.apiUrl}/recommendations/ignored`, { tmdbId });
  }

  addIgnoredBulk(tmdbIds: number[]): Observable<any> {
    return this.http.post(`${environment.apiUrl}/recommendations/ignored`, { tmdbIds });
  }

  removeIgnored(tmdbId: number): Observable<any> {
    return this.http.delete(`${environment.apiUrl}/recommendations/ignored`, {
      body: { tmdbId }
    });
  }

  removeIgnoredBulk(tmdbIds: number[]): Observable<any> {
    return this.http.delete(`${environment.apiUrl}/recommendations/ignored`, {
      body: { tmdbIds }
    });
  }
}
