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
  number: number;
  wholeSeason: boolean;
  missingCount: number;
  episodes: Episode[];
}

export interface IncompleteShow {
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

export interface CompletenessStatus {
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

  status(source: MediaServerSource) {
    return this.http.get<CompletenessStatus>(this.url, { params: new HttpParams().set('source', source) });
  }

  scan(source: MediaServerSource, libraries: string[]) {
    return this.http.post(`${this.url}/scan`, { libraries }, { params: new HttpParams().set('source', source) });
  }

  setExclusion(source: MediaServerSource, exclusion: EpisodeExclusion, exclude: boolean) {
    return this.http.put<CompletenessStatus>(`${this.url}/exclusions`, { ...exclusion, exclude }, {
      params: new HttpParams().set('source', source),
    });
  }
}
