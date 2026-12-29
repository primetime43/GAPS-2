import type { MovieSnapshot } from './recommendation.service';
import { Injectable } from '@angular/core';
import { HttpClient, HttpParams } from '@angular/common/http';
import { Observable } from 'rxjs';
import { map } from 'rxjs/operators';
import { environment } from '../../environments/environment';
import { ApiMessage } from '../models/api-response.model';
import { ScanStatus } from '../models/scan-status.model';

export interface TvdbConfig {
  enabled: boolean;
  api_key: string;
  pin: string;
  language: string;
  provider?: 'tvdb' | 'tmdb';
  tvdb_enabled?: boolean;
  tmdb_enabled?: boolean;
  selected_enabled?: boolean;
}

export interface TvdbGap {
  tvdbId?: number;
  tmdbId?: number;
  imdbId?: string;
  name: string;
  year: string | number;
  releaseDate?: string;
  libraries?: string[];
  posterUrl: string | null;
  overview: string;
  slug?: string | null;
  franchiseName: string;
  recommendationSource?: string;
  owned: boolean;
}

export interface TvdbCustomList {
  id: number;
  name: string;
  url: string;
}

export interface TvdbShowGaps extends MovieSnapshot {
  gaps: TvdbGap[];
  hasOfficialList: boolean;
  customLists: TvdbCustomList[];
}

export interface TvdbScanProgress extends MovieSnapshot {
  status: 'idle' | 'scanning' | 'done' | 'error' | 'cancelled';
  phase: 'shows' | 'franchises' | 'titles';
  processed: number;
  total: number;
  current_show: string;
  franchises_found: number;
  gaps: TvdbGap[];
  total_owned: number;
  libraries: string[];
  completed_at: string | null;
  scan_warning?: string;
  error: string | null;
}

export interface TvdbScanRequest {
  provider?: 'tvdb' | 'tmdb';
  source?: string;
  libraryName?: string;
  libraryNames?: string[];
  showExisting?: boolean;
  freshScan?: boolean;
}

@Injectable({ providedIn: 'root' })
export class TvdbService {
  constructor(private http: HttpClient) {}

  getConfig(): Observable<TvdbConfig> {
    return this.http.get<TvdbConfig>(`${environment.apiUrl}/tvdb/config`);
  }

  saveConfig(config: Partial<TvdbConfig>): Observable<TvdbConfig> {
    return this.http.post<TvdbConfig>(`${environment.apiUrl}/tvdb/config`, config);
  }

  clearConfig(): Observable<ApiMessage> {
    return this.http.delete<ApiMessage>(`${environment.apiUrl}/tvdb/config`);
  }

  testConnection(apiKey: string, pin: string): Observable<ApiMessage> {
    return this.http.post<ApiMessage>(`${environment.apiUrl}/tvdb/test`, { api_key: apiKey, pin });
  }

  startScan(req: TvdbScanRequest): Observable<{ status: string; total_owned: number; provider?: ScanStatus['provider'] }> {
    return this.http.post<{ status: string; total_owned: number; provider?: ScanStatus['provider'] }>(
      `${environment.apiUrl}/tvdb/scan`,
      req,
    );
  }

  getGapsForShow(
    tvdbId: number,
    libraryNames: string[],
    showExisting: boolean,
    source: string = 'plex',
  ): Observable<TvdbGap[]> {
    return this.getShowGaps(tvdbId, libraryNames, showExisting, source, null, 'tvdb', false).pipe(map(res => res.gaps));
  }

  getShowGaps(
    providerId: number,
    libraryNames: string[],
    showExisting: boolean,
    source: string = 'plex',
    listId: number | null = null,
    provider: 'tvdb' | 'tmdb' = 'tvdb',
    paged = true,
  ): Observable<TvdbShowGaps> {
    let params = new HttpParams()
      .set(provider === 'tmdb' ? 'tmdbId' : 'tvdbId', providerId.toString())
      .set('provider', provider)
      .set('showExisting', showExisting.toString())
      .set('source', source);
    if (paged) params = params.set('paged', 'true');
    if (listId !== null) params = params.set('listId', listId.toString());
    for (const lib of libraryNames) {
      params = params.append('libraryNames', lib);
    }
    return this.http.get<TvdbShowGaps>(`${environment.apiUrl}/tvdb/show`, { params });
  }

  getScanProgress(provider?: 'tvdb' | 'tmdb', completed = false): Observable<TvdbScanProgress> {
    const params: Record<string, string> = { paged: 'true' };
    if (provider) params['provider'] = provider;
    if (completed) params['completed'] = 'true';
    return this.http.get<TvdbScanProgress>(`${environment.apiUrl}/tvdb/scan/progress`, { params });
  }

  getScanStatus(provider?: 'tvdb' | 'tmdb'): Observable<ScanStatus> {
    return this.http.get<ScanStatus>(`${environment.apiUrl}/tvdb/scan/progress`, {
      params: provider ? { summary: 'true', provider } : { summary: 'true' },
    });
  }

  cancelScan(provider?: 'tvdb' | 'tmdb'): Observable<{ cancelled: boolean }> {
    return this.http.post<{ cancelled: boolean }>(
      `${environment.apiUrl}/tvdb/scan/cancel`, provider ? { provider } : {},
    );
  }

  getIgnored(provider: 'tvdb' | 'tmdb' = 'tvdb'): Observable<number[]> {
    return this.http
      .get<{ ignored: number[] }>(`${environment.apiUrl}/tvdb/ignored`, { params: { provider } })
      .pipe(map((res) => res.ignored));
  }

  addIgnored(id: number, provider: 'tvdb' | 'tmdb' = 'tvdb'): Observable<any> {
    return this.http.post(`${environment.apiUrl}/tvdb/ignored`, provider === 'tmdb'
      ? { provider, tmdbId: id } : { provider, tvdbId: id });
  }

  addIgnoredBulk(ids: number[], provider: 'tvdb' | 'tmdb' = 'tvdb'): Observable<any> {
    return this.http.post(`${environment.apiUrl}/tvdb/ignored`, provider === 'tmdb'
      ? { provider, tmdbIds: ids } : { provider, tvdbIds: ids });
  }

  removeIgnored(id: number, provider: 'tvdb' | 'tmdb' = 'tvdb'): Observable<any> {
    return this.http.delete(`${environment.apiUrl}/tvdb/ignored`, { body: provider === 'tmdb'
      ? { provider, tmdbId: id } : { provider, tvdbId: id } });
  }

  removeIgnoredBulk(ids: number[], provider: 'tvdb' | 'tmdb' = 'tvdb'): Observable<any> {
    return this.http.delete(`${environment.apiUrl}/tvdb/ignored`, { body: provider === 'tmdb'
      ? { provider, tmdbIds: ids } : { provider, tvdbIds: ids } });
  }
}
