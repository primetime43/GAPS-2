import { HttpClient, HttpParams } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../environments/environment';
import { MediaServerSource } from './active-server.service';

interface Episode {
  number: number;
  name: string;
  airDate: string;
  owned?: boolean;
}

export interface EpisodeSeason {
  total?: number;
  visible?: number;
  number: number;
  wholeSeason: boolean;
  missingCount: number;
  episodes: Episode[];
}

export interface IncompleteShow {
  orphanedAt?: string;
  position?: number;
  shared?: string[];
  tmdbId: number;
  name: string;
  year: number | null;
  posterUrl?: string | null;
  library: string;
  missingEpisodeCount: number;
  affectedSeasonCount: number;
  seasons: EpisodeSeason[];
}

export interface EpisodeExclusion {
  tmdbId: number;
  name: string;
  season: number | null;
  episode: number | null;
  year?: number | null;
  posterUrl?: string | null;
  library?: string;
  episodeName?: string | null;
  airDate?: string | null;
}

export type EpisodeQuery = Record<string, string | number | boolean>;

export interface EpisodeWindow {
  cleanup?: { total: number; version: string; automatic: boolean };
  snapshotId: string;
  total: number;
  page: number;
  shows: (IncompleteShow & { exclusion?: { wholeShow: boolean; episodeCount: number } })[];
  counts: Record<'all' | 'owned' | 'missing', number>;
  years: number[];
  excludedYears: number[];
  exclusionLibraries: string[];
  exclusionCount: number;
  issueCount: number;
}

export interface CompletenessStatus {
  manual?: boolean;
  runId?: string;
  activeLibraries?: string[];
  cancelling?: boolean;
  cancelledRunId?: string;
  window?: EpisodeWindow;
  scanning: boolean;
  error: string | null;
  progress?: { processed: number; total: number; currentShow: string } | null;
  exclusions: EpisodeExclusion[];
  result: {
    libraries: string[];
    checkedCount: number;
    uncheckedCount: number;
    uncheckedDetails?: string[];
    incompleteCount: number;
    completedAt: string;
    includesOwnedEpisodes?: boolean;
    shows: IncompleteShow[];
  } | null;
}

@Injectable({ providedIn: 'root' })
export class TvCompletenessService {
  private readonly url = `${environment.apiUrl}/tv-completeness`;

  constructor(private http: HttpClient) {}

  cleanOrphans(source: MediaServerSource, version: string, search: string, specials: boolean) {
    return this.http.post<void>(`${this.url}/orphans`, { version, search, specials }, { params: { source } });
  }

  status(source: MediaServerSource, query: EpisodeQuery = {}) {
    return this.http.get<CompletenessStatus>(this.url, { params: { source, paged: true, ...query } });
  }

  details(source: MediaServerSource, query: EpisodeQuery) {
    return this.http.get<{ seasons: EpisodeSeason[]; episodes: Episode[]; details: string[] }>(
      this.url, { params: { source, paged: true, ...query } });
  }

  seasonBatch(source: MediaServerSource, query: EpisodeQuery) {
    return this.http.get<{ details: Record<string, EpisodeSeason[]> }>(
      this.url, { params: { source, paged: true, ...query } });
  }

  export(source: MediaServerSource, query: EpisodeQuery) {
    return this.http.get(this.url, { params: { source, paged: true, ...query }, responseType: 'blob' });
  }

  summary(source: MediaServerSource) {
    return this.http.get<{ scanning: boolean; completedAt?: string }>(this.url, { params: { source, summary: true } });
  }

  cancel(source: MediaServerSource, runId: string) {
    return this.http.post<{ cancelled: boolean }>(`${this.url}/scan/cancel`, { runId }, { params: { source } });
  }

  scan(source: MediaServerSource, libraries: string[]) {
    return this.http.post(`${this.url}/scan`, { libraries }, { params: new HttpParams().set('source', source) });
  }

  setExclusion(source: MediaServerSource, exclusion: EpisodeExclusion, exclude: boolean, query?: EpisodeQuery) {
    return this.http.put<CompletenessStatus>(`${this.url}/exclusions`, { ...exclusion, exclude }, {
      params: query ? { source, paged: true, ...query } : { source },
    });
  }
}
