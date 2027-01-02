import { AudioCompliance, AudioItem, AudioResult } from '../../services/audio-analysis.service';

export interface AudioFilters {
  orphans?: boolean;
  library: string;
  query: string;
  available: string;
  missing: string;
  missingPreferred: boolean;
  monolingual: boolean;
  multilingualWithoutPreferred: boolean;
  languageCount: number | null;
  unknown: boolean;
  inconsistent: boolean;
  grouped: boolean | 'standalone';
  view: 'matching' | 'all' | 'compliant' | 'issues' | 'undetermined';
}

export const DEFAULT_AUDIO_FILTERS: AudioFilters = {
  library: '', query: '', available: '', missing: '', missingPreferred: false, monolingual: false,
  multilingualWithoutPreferred: false, languageCount: null, unknown: false, inconsistent: false,
  grouped: true, view: 'matching',
};

export interface AudioGroup {
  shown?: number;
  unavailable?: AudioExclusion;
  excludedSeasons?: number;
  excludedEpisodes?: number;
  libraries: string[];
  key: string;
  exclusion: string;
  title: string;
  library: string;
  year: number | null;
  posterUrl: string | null;
  webUrl: string | null;
  status: AudioCompliance;
  languages: string[];
  count: number;
  issues: number;
  undetermined: number;
  inconsistent: boolean;
  rows: AudioItem[];
  collectionRows: AudioItem[];
  seasons: {
    count?: number; key: string; number: number | null; status: AudioCompliance; webUrl: string | null;
    rows: AudioItem[];
    compact?: { templates: Partial<AudioItem>[]; episodes: [number, Partial<AudioItem>][] };
  }[];
}

export function expandInlineEpisodes(groups: AudioGroup[]): void {
  for (const group of groups) {
    for (const season of group.seasons) {
      if (!season.compact) continue;
      const { templates, episodes } = season.compact;
      season.rows = episodes.map(([index, fields]) => ({ ...templates[index], ...fields } as AudioItem));
      delete season.compact;
    }
  }
}

export type AudioSort = 'title' | 'library' | 'year' | 'issues';

export interface AudioExclusion {
  key: string;
  label: string;
  scope: 'collection' | 'show' | 'season' | 'episode' | 'movie';
  posterUrl: string | null;
  rows: AudioItem[];
  libraries: string[];
}

export function audioExclusions(result: AudioResult | null, exclusions: Record<string, string>, kind: AudioResult['settings']['kind']): AudioExclusion[] {
  const entries = new Map<string, AudioExclusion>();
  for (const [key, label] of Object.entries(exclusions)) {
    const scope = key.startsWith('collection/') ? 'collection' : key.startsWith('show/')
      ? (key.includes('/season/') ? 'season' : 'show')
      : kind === 'tv' ? 'episode' : 'movie';
    entries.set(key, { key, label, scope, posterUrl: null, rows: [], libraries: [] });
  }
  if (entries.size) {
    const seen = new Set<string>();
    const add = (key: string, item: AudioItem, posterUrl: string | null) => {
      const entry = entries.get(key);
      if (!entry) return;
      entry.posterUrl ??= posterUrl;
      entry.rows.push(item);
    };
    for (const item of result?.rows ?? []) {
      const identity = audioItemIdentity(item);
      if (seen.has(identity)) continue;
      seen.add(identity);
      add(itemKey(item), item, item.posterUrl);
      if (item.seriesId) {
        const series = `show/${item.seriesId}`;
        add(series, item, item.posterUrl);
        add(seasonKey(series, item), item, item.posterUrl);
      }
      for (const collection of item.collections) {
        add(`collection/${collection.id}`, item, collection.posterUrl ?? null);
      }
    }
  }
  for (const entry of entries.values()) {
    entry.libraries = [...new Set(entry.rows.map(item => item.library))].sort();
    entry.rows.sort((a, b) => (a.season ?? Infinity) - (b.season ?? Infinity)
      || (a.episode ?? Infinity) - (b.episode ?? Infinity)
      || a.title.localeCompare(b.title) || a.library.localeCompare(b.library));
  }
  return [...entries.values()].sort((a, b) => a.label.localeCompare(b.label) || a.key.localeCompare(b.key));
}

export function audioItemIdentity(item: AudioItem): string {
  return JSON.stringify([item.library, item.id]);
}

export function sortAudioGroups(groups: AudioGroup[], sort: AudioSort, direction: 'asc' | 'desc'): void {
  const multiplier = direction === 'asc' ? 1 : -1;
  groups.sort((a, b) => {
    const title = a.title.localeCompare(b.title) || a.library.localeCompare(b.library);
    if (sort === 'title') return title * multiplier;
    if (sort === 'library') return a.library.localeCompare(b.library) * multiplier || title;
    if (sort === 'issues') return (a.issues - b.issues) * multiplier || title;
    if (a.year === null || b.year === null) return Number(a.year === null) - Number(b.year === null) || title;
    return (a.year - b.year) * multiplier || title;
  });
}

export function itemKey(item: AudioItem): string {
  return `item/${item.id}`;
}

export function audioResults(result: AudioResult, filters: AudioFilters, exclusions: Record<string, string>,
                             sort: AudioSort = 'title', direction: 'asc' | 'desc' = 'asc') {
  const groups = new Map<string, AudioGroup>();
  const items = new Map<string, AudioItem[]>();
  const query = filters.query.trim().toLocaleLowerCase();
  const grouped = filters.grouped === true || filters.inconsistent;
  const standaloneOnly = result.settings.kind === 'movie' && !grouped && filters.grouped === 'standalone';
  for (const item of result.rows) {
    if (standaloneOnly && item.collections.length) continue;
    if (Object.hasOwn(exclusions, itemKey(item))) continue;
    const series = item.seriesId ? `show/${item.seriesId}` : '';
    if (series && (Object.hasOwn(exclusions, series) || Object.hasOwn(exclusions, seasonKey(series, item)))) continue;
    if (item.collections.some(collection => Object.hasOwn(exclusions, `collection/${collection.id}`))) continue;
    // After a failed lookup, rows without memberships may still belong to a collection.
    const groupByCollection = grouped && (item.collections.length > 0 || !result.collectionWarning);
    const memberships = grouped && result.settings.kind === 'tv'
      ? [{ key: series || itemKey(item), title: item.seriesTitle || '', poster: item.posterUrl }]
      : groupByCollection
        ? item.collections.map(collection => ({
          key: `collection/${collection.id}`, title: collection.name, poster: collection.posterUrl ?? null,
        }))
        : [{ key: itemKey(item), title: item.title, poster: item.posterUrl }];
    for (const membership of memberships) {
      const groupKey = JSON.stringify([membership.key.startsWith('collection/') ? '' : item.library, membership.key]);
      if (!groups.has(groupKey)) {
        groups.set(groupKey, {
          key: groupKey, libraries: [], exclusion: membership.key, title: membership.title, library: item.library,
          year: membership.key.startsWith('collection/') ? null : item.year, posterUrl: membership.poster,
          webUrl: null, status: 'compliant',
          languages: [], count: 0, issues: 0, undetermined: 0, inconsistent: false,
          rows: [], collectionRows: [], seasons: [],
        });
        items.set(groupKey, []);
      }
      const group = groups.get(groupKey)!;
      group.posterUrl ??= membership.poster;
      group.webUrl ??= item.seriesWebUrl ?? null;
      items.get(groupKey)!.push(item);
    }
  }

  const visible = new Map<string, AudioItem>();
  const displayedGroups: AudioGroup[] = [];
  for (const group of groups.values()) {
    const all = items.get(group.key)!;
    const signatures = new Set(all.filter(item => !item.unknown).map(item =>
      [...new Set((item.versions ?? [item]).map(version => version.languages.join(',')))].sort().join('|')));
    group.inconsistent = signatures.size > 1;
    if (filters.inconsistent && !group.inconsistent) continue;
    const libraryItems = filters.library ? all.filter(item => item.library === filters.library) : all;
    if (!libraryItems.length) continue;
    group.libraries = [...new Set(all.map(item => item.library))].sort();
    group.library = [...new Set(libraryItems.map(item => item.library))].sort().join(', ');
    const matchesTitle = group.title.toLocaleLowerCase().includes(query);
    const matches = libraryItems.filter(item => {
      if (query && !matchesTitle && !item.title.toLocaleLowerCase().includes(query)
          && !item.seriesTitle?.toLocaleLowerCase().includes(query)
          && !(group.exclusion.startsWith('item/') && item.collections.some(collection =>
            collection.name.toLocaleLowerCase().includes(query)))) return false;
      if (filters.available && !item.languages.includes(filters.available)) return false;
      if (filters.missing && (item.unknown || item.languages.includes(filters.missing))) return false;
      if (filters.missingPreferred && !item.missingPreferred) return false;
      const languageCount = item.versions ? Math.max(...item.versions.map(version => version.languages.length)) : item.languages.length;
      if (filters.monolingual && (item.unknown || languageCount !== 1)) return false;
      if (filters.multilingualWithoutPreferred && (languageCount < 2 || !item.missingPreferred)) return false;
      if (filters.languageCount !== null && languageCount !== filters.languageCount) return false;
      return !filters.unknown || !!item.unknown;
    });
    if (!matches.length) continue;

    group.rows = filters.view === 'all' ? libraryItems : matches.filter(item =>
      filters.view === 'matching' || item.status === filters.view
      || (filters.view === 'issues' && item.status === 'undetermined'));
    if (!group.rows.length) continue;
    if (group.exclusion.startsWith('collection/')) {
      group.collectionRows = all;
      group.year = all.reduce<number | null>((year, item) =>
        item.year !== null && (year === null || item.year < year) ? item.year : year, null);
    }
    group.count = all.length;
    group.status = all.some(item => item.status === 'issues') ? 'issues'
      : all.some(item => item.status === 'undetermined') ? 'undetermined' : 'compliant';
    group.issues = group.rows.filter(item => item.status === 'issues').length;
    group.undetermined = group.rows.filter(item => item.status === 'undetermined').length;
    group.languages = [...new Set(all.flatMap(item => item.languages))].sort();
    const seasons = new Map<number | null, AudioGroup['seasons'][number]>();
    for (const item of group.rows) {
      visible.set(audioItemIdentity(item), item);
      if (result.settings.kind !== 'tv') continue;
      if (!seasons.has(item.season)) seasons.set(item.season, {
        key: seasonKey(group.exclusion, item), number: item.season, status: 'compliant', webUrl: null, rows: [],
      });
      const season = seasons.get(item.season)!;
      season.webUrl ??= item.seasonWebUrl ?? null;
      season.rows.push(item);
    }
    // Like the show badge, keep the season diagnostic stable when filtering episodes.
    if (seasons.size) {
      for (const item of all) {
        const season = seasons.get(item.season);
        if (season && (season.status === 'compliant' || item.status === 'issues')) {
          season.status = item.status;
        }
      }
    }
    group.seasons = [...seasons.values()].sort((a, b) => (a.number ?? Infinity) - (b.number ?? Infinity));
    for (const season of group.seasons) {
      season.rows.sort((a, b) => (a.episode ?? Infinity) - (b.episode ?? Infinity) || a.title.localeCompare(b.title));
    }
    displayedGroups.push(group);
  }
  const displayed = [...visible.values()];
  sortAudioGroups(displayedGroups, sort, direction);
  return {
    groups: displayedGroups,
    collections: displayedGroups.filter(group => group.exclusion.startsWith('collection/')).length,
    count: displayed.length,
    issues: displayed.filter(item => item.status === 'issues').length,
    undetermined: displayed.filter(item => item.status === 'undetermined').length,
  };
}

// Index direct and inherited rules separately from the rows displayed in each group.
export function excludedAudio(result: AudioResult, entries: AudioExclusion[], filters: AudioFilters,
                               sort: AudioSort, direction: 'asc' | 'desc') {
  const excluded = new Map<string, AudioItem>();
  const rules = new Map<string, AudioExclusion[]>();
  for (const entry of entries) {
    for (const item of entry.rows) {
      const key = audioItemIdentity(item);
      excluded.set(key, item);
      const matching = rules.get(key) ?? [];
      matching.push(entry);
      rules.set(key, matching);
    }
  }

  const rows = [...excluded.values()].map(item => {
    if (result.settings.kind === 'tv') return item;
    const sources = rules.get(audioItemIdentity(item))!;
    if (sources.some(rule => rule.scope === 'movie')) return item;
    // Do not place an inherited exclusion under an unrelated collection.
    return { ...item, collections: item.collections.filter(collection =>
      sources.some(rule => rule.key === 'collection/' + collection.id)) };
  });
  const results = audioResults({ ...result, rows }, filters, {}, sort, direction);
  if (result.settings.kind === 'tv') {
    const keys = new Set(entries.map(entry => entry.key));
    for (const group of results.groups) {
      group.excludedSeasons = group.seasons.filter(season => keys.has(season.key)).length;
      group.excludedEpisodes = group.rows.filter(item => keys.has(itemKey(item))).length;
    }
  }
  const query = filters.query.trim().toLocaleLowerCase();
  if (filters.grouped !== 'standalone' && !filters.library && !filters.available && !filters.missing && !filters.missingPreferred &&
      !filters.monolingual && !filters.multilingualWithoutPreferred && filters.languageCount === null &&
      !filters.inconsistent && !filters.unknown && (filters.view === 'matching' || filters.view === 'all')) {
    for (const entry of entries) {
      if (entry.rows.length || !entry.label.toLocaleLowerCase().includes(query)) continue;
      results.groups.push({
        key: entry.key, exclusion: entry.key, title: entry.label, unavailable: entry,
        library: '', libraries: [], year: null, posterUrl: null, webUrl: null,
        status: 'undetermined', languages: [], count: 0, issues: 0, undetermined: 0,
        inconsistent: false, rows: [], collectionRows: [], seasons: [],
      });
    }
    sortAudioGroups(results.groups, sort, direction);
  }
  return { results, rules };
}

function seasonKey(series: string, item: AudioItem): string {
  return `${series}/season/${item.season ?? 'unknown'}`;
}

