import { Injectable } from '@angular/core';
import type { MediaServerSource } from './active-server.service';

type ScanFeature = 'movie' | 'tv' | 'episodes';

@Injectable({ providedIn: 'root' })
export class ScanLibrarySelectionService {
  private readonly selections = new Map<string, string[]>();

  read(feature: ScanFeature, source: MediaServerSource, server: string): string[] | null {
    const key = this.key(feature, source, server);
    const draft = this.selections.get(key);
    if (draft) return [...draft];
    try {
      const stored: unknown = JSON.parse(localStorage.getItem(key) ?? 'null');
      return Array.isArray(stored) && stored.every(library => typeof library === 'string') ? stored : null;
    } catch {
      return null;
    }
  }

  save(feature: ScanFeature, source: MediaServerSource, server: string, libraries: string[]): void {
    const key = this.key(feature, source, server);
    this.selections.set(key, [...libraries]);
    try { localStorage.setItem(key, JSON.stringify(libraries)); } catch { /* storage can be disabled */ }
  }

  private key(feature: ScanFeature, source: MediaServerSource, server: string): string {
    return 'gaps2.scan-libraries.' + JSON.stringify([feature, source, server]);
  }
}
