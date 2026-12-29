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

  scan(source: MediaServerSource, libraries: string[]) {
    return this.http.post(`${this.url}/scan`, { libraries }, { params: new HttpParams().set('source', source) });
  }

  setExclusion(source: MediaServerSource, exclusion: EpisodeExclusion, exclude: boolean, query?: EpisodeQuery) {
    return this.http.put<CompletenessStatus>(`${this.url}/exclusions`, { ...exclusion, exclude }, {
      params: query ? { source, paged: true, ...query } : { source },
    });
  }
}
