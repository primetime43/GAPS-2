import { HttpClient, HttpParams } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../environments/environment';
import { MediaServerSource } from './active-server.service';

interface MissingEpisode {
  number: number;
  name: string;
  airDate: string;
}

interface MissingSeason {
  number: number;
  wholeSeason: boolean;
  episodes: MissingEpisode[];
}

export interface IncompleteShow {
  tmdbId: number;
  name: string;
  year: number | null;
  library: string;
  seasons: MissingSeason[];
}

export interface EpisodeExclusion {
  tmdbId: number;
  name: string;
  season: number | null;
  episode: number | null;
}

export interface CompletenessStatus {
  scanning: boolean;
  error: string | null;
  exclusions: EpisodeExclusion[];
  result: {
    libraries: string[];
    checkedCount: number;
    uncheckedCount: number;
    incompleteCount: number;
    completedAt: string;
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
