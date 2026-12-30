import { HttpClient, HttpParams } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../environments/environment';
import { MediaServerSource } from './active-server.service';

export type AudioMedia = 'movie' | 'tv';
export type AudioCompliance = 'compliant' | 'issues' | 'undetermined';

export interface AudioSchedule {
  preset: string;
  hour: number;
  minute: number;
  day: string;
  zone: string;
}

export interface AudioSettings {
  name: string;
  kind: AudioMedia;
  libraries: string[];
  preferred: string | null;
  required: string[];
  minimum: number;
  multilingual: boolean;
  schedule: AudioSchedule | null;
}

export interface AudioProfile extends AudioSettings {
  id: string;
  exclusions: Record<string, string>;
  nextRunAt?: string | null;
  lastRun?: AudioRun | null;
}

export interface AudioProfilesResponse {
  profiles: AudioProfile[];
  languages: AudioLanguage[];
  recoverableCount?: number;
}

export interface AudioVersion {
  height?: number | null;
  languages: string[];
  missing: string[];
  unknown: 'unspecified' | 'unavailable' | null;
  status: AudioCompliance;
  missingPreferred: boolean;
  belowMinimum: boolean;
}

export interface AudioItem extends AudioVersion {
  id: string;
  title: string;
  library: string;
  year: number | null;
  posterUrl: string | null;
  webUrl?: string | null;
  seriesId: string | null;
  seriesTitle: string | null;
  seriesWebUrl?: string | null;
  seasonWebUrl?: string | null;
  season: number | null;
  episode: number | null;
  collections: { id: string; name: string; posterUrl?: string }[];
  versions?: AudioVersion[];
}

export interface AudioProgress {
  trigger?: 'manual' | 'scheduled';
  processed: number;
  total: number;
  library: string;
  itemsProcessed: number;
  libraryItemsProcessed: number;
  libraryItemsTotal: number | null;
  cancelling: boolean;
  phase: 'queued' | 'library' | 'collections';
}

export interface AudioRun {
  trigger: 'scheduled' | 'manual';
  status: 'completed' | 'cancelled' | 'failed' | 'skipped';
  startedAt: string | null;
  completedAt: string;
  errorKey?: string | null;
}

export interface AudioScanStatus {
  progress: AudioProgress | null;
  error: string | null;
  errorKey?: string | null;
  lastRun?: AudioRun | null;
}

export interface AudioStatus extends AudioScanStatus {
  snapshotId?: string;
  profile: AudioProfile;
  result: AudioResult | null;
  languageLabels?: AudioLanguage[];
}

export interface AudioResult {
  completedAt: string;
  settings: AudioSettings;
  rows: AudioItem[];
  collectionWarning: boolean;
  versionAware?: boolean;
}

export interface AudioLanguage {
  code: string;
  name: string;
}

@Injectable({ providedIn: 'root' })
export class AudioAnalysisService {
  private readonly url = `${environment.apiUrl}/audio-analysis`;

  constructor(private http: HttpClient) {}

  profiles(source: MediaServerSource) {
    return this.http.get<AudioProfilesResponse>(this.url, {
      params: new HttpParams().set('source', source),
    });
  }

  recoverProfiles(source: MediaServerSource) {
    return this.http.post<{ profiles: AudioProfile[] }>(`${this.url}/recover`, {}, { params: { source } });
  }

  searchLanguages(source: MediaServerSource, query: string) {
    return this.http.get<AudioLanguage[]>(`${this.url}/languages`, { params: { source, query } });
  }

  status(source: MediaServerSource, id: string) {
    return this.http.get<AudioStatus>(`${this.url}/${id}`, { params: { source, paged: true, monitor: true } });
  }

  cleanOrphans(source: MediaServerSource, id: string, version: string, search: string, snapshotId: string) {
    return this.http.post<void>(`${this.url}/${id}/orphans`, { version, search, snapshotId }, { params: { source } });
  }

  resultsPage<T>(source: MediaServerSource, id: string, query: { kind?: AudioMedia; [key: string]: unknown }) {
    return this.http.post<T>(`${this.url}/${id}/${query.kind === 'tv' ? 'episodes' : 'movies'}`, query, { params: { source } });
  }

  downloadResults(source: MediaServerSource, id: string, query: { kind?: AudioMedia; [key: string]: unknown }) {
    return this.http.post(`${this.url}/${id}/${query.kind === 'tv' ? 'episodes' : 'movies'}`, query, { params: { source }, responseType: 'blob' });
  }

  progress(source: MediaServerSource, id: string) {
    return this.http.get<AudioScanStatus>(`${this.url}/${id}`, {
      params: { source, summary: true },
    });
  }

  save(source: MediaServerSource, settings: AudioSettings, id: string) {
    const options = { params: { source } };
    return id
      ? this.http.put<AudioProfile>(`${this.url}/${id}`, settings, options)
      : this.http.post<AudioProfile>(this.url, settings, options);
  }

  scan(source: MediaServerSource, id: string) {
    return this.http.post<void>(`${this.url}/${id}/scan`, {}, { params: { source } });
  }

  cancel(source: MediaServerSource, id: string) {
    return this.http.delete<void>(`${this.url}/${id}/scan`, { params: { source } });
  }

  exclude(source: MediaServerSource, id: string, key: string, excluded: boolean, snapshotId?: string) {
    return this.http.put<Record<string, string>>(`${this.url}/${id}/exclusions`, { key, excluded, snapshotId }, {
      params: { source },
    });
  }

  remove(source: MediaServerSource, id: string) {
    return this.http.delete<void>(`${this.url}/${id}`, { params: { source } });
  }
}

