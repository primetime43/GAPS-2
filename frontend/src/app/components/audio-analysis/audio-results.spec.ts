import { AudioItem, AudioResult } from '../../services/audio-analysis.service';
import { audioExclusions, audioResults, excludedAudio, expandInlineEpisodes, DEFAULT_AUDIO_FILTERS } from './audio-results';

function item(overrides: Partial<AudioItem>): AudioItem {
  return {
    id: '1', title: 'First', library: 'Movies', year: 2020, posterUrl: null,
    seriesId: null, seriesTitle: null, season: null, episode: null,
    collections: [{id: 'saga', name: 'The Saga'}], languages: ['en', 'fr'], missing: [],
    unknown: null, status: 'compliant', missingPreferred: false, belowMinimum: false, ...overrides,
  };
}

function result(rows: AudioItem[], kind: 'movie' | 'tv' = 'movie'): AudioResult {
  return {
    rows, completedAt: '2026-12-16T00:00:00Z', collectionWarning: false,
    settings: {
      kind, name: 'French', libraries: ['Movies', 'Archive'], preferred: 'fr', required: [],
      multilingual: false, minimum: 1, schedule: null,
    },
  };
}

describe('Audio analysis result filters', () => {
  it('expands inline episodes once and preserves optional fields and legacy rows', () => {
    const show = item({ seriesId: 's', seriesTitle: 'Saga', season: 1, episode: 1 });
    const groups = audioResults(result([show], 'tv'), DEFAULT_AUDIO_FILTERS, {}).groups;
    const season = groups[0].seasons[0];
    season.rows = [];
    season.compact = {
      templates: [show, { ...show, languages: ['es'] }],
      episodes: [[1, { id: '2', episode: 2, webUrl: null }], [0, {}]],
    };
    expandInlineEpisodes(groups);
    expandInlineEpisodes(groups);
    expect(season.compact).toBeUndefined();
    expect(season.rows).toEqual([{ ...show, id: '2', episode: 2, webUrl: null, languages: ['es'] }, show]);
  });

  it('only includes standalone movies in the per-movie view, including exclusions', () => {
    const scan = result([item({}), item({ id: '2', title: 'Spotlight', collections: [] })]);
    const entries = audioExclusions(scan, { 'item/2': 'Spotlight' }, 'movie');
    for (const grouped of [true, 'standalone', false] as const) {
      const filters = { ...DEFAULT_AUDIO_FILTERS, grouped };
      const results = audioResults(scan, filters, {});
      expect(results.count).toBe(grouped ? 1 : 2);
      expect(results.groups.length).toBe(grouped ? 1 : 2);
      expect(audioResults(scan, { ...filters, query: 'Spotlight' }, {}).count).toBe(grouped === true ? 0 : 1);
      expect(excludedAudio(scan, entries, filters, 'title', 'asc').results.count).toBe(grouped === true ? 0 : 1);
    }
  });

  it('lists episodes independently, searches by show and retains inherited exclusions', () => {
    const show = { seriesId: 'bb', seriesTitle: 'Breaking Bad', collections: [], season: 1 };
    const scan = result([
      item({ ...show, episode: 1, title: 'Pilot' }),
      item({ ...show, episode: 2, id: '2', title: 'Choice', languages: ['en'] }),
    ], 'tv');
    const filters = { ...DEFAULT_AUDIO_FILTERS, grouped: false, query: 'breaking' };
    const flat = audioResults(scan, filters, {});
    expect(flat.groups.map(g => g.title)).toEqual(['Choice', 'Pilot']);
    expect(flat.groups.every(g => g.rows.length === 1)).toBeTrue();
    const rules = { 'show/bb/season/1': 'Season one' };
    expect(audioResults(scan, filters, rules).count).toBe(0);
    const excluded = excludedAudio(scan, audioExclusions(scan, rules, 'tv'), filters, 'title', 'asc');
    expect(excluded.results.groups.length).toBe(2);
    expect([...excluded.rules.values()].every(entries => entries[0].scope === 'season')).toBeTrue();
    expect(audioResults(scan, { ...filters, inconsistent: true }, {}).groups[0].count).toBe(2);
  });

  it('keeps unclassified movies visible in grouped results and exclusions after a failed collection lookup', () => {
    const unresolved = item({ id: '2', title: 'Unclassified movie', collections: [] });
    const scan = { ...result([item({}), unresolved]), collectionWarning: true };
    const rules = { 'item/2': unresolved.title };
    const entries = audioExclusions(scan, rules, 'movie');

    expect(audioResults(scan, DEFAULT_AUDIO_FILTERS, {}).groups.map(group => group.exclusion))
      .toEqual(['collection/saga', 'item/2']);
    expect(audioResults(scan, DEFAULT_AUDIO_FILTERS, rules).groups.map(group => group.exclusion))
      .toEqual(['collection/saga']);
    expect(excludedAudio(scan, entries, DEFAULT_AUDIO_FILTERS, 'title', 'asc').results.groups[0].rows)
      .toEqual([unresolved]);
  });

  it('paginates excluded episodes by show and library and preserves independent season rules', () => {
    const base = { seriesId: 'bb', seriesTitle: 'Breaking Bad', collections: [], season: 1 };
    const scan = result([
      item({ ...base, id: 'one', episode: 1, title: 'Pilot' }),
      item({ ...base, id: 'two', episode: 2, title: 'Choice', languages: ['en'], status: 'issues' }),
      item({ ...base, id: 'three', season: 2, episode: 1, title: 'Second season' }),
      item({ ...base, id: 'four', season: 2, episode: 2, library: 'Archive', title: 'Archived' }),
    ], 'tv');
    const individual = { 'item/one': 'Pilot', 'item/two': 'Choice' };
    const mixed = { ...individual, 'show/bb/season/2': 'Breaking Bad' };
    const view = (rules: Record<string, string>, query = '') => excludedAudio(scan,
      audioExclusions(scan, rules, 'tv'), { ...DEFAULT_AUDIO_FILTERS, query }, 'title', 'asc');
    const groups = view(mixed).results.groups;
    expect(groups.length).toBe(2);
    expect(groups.find(group => group.library === 'Movies')).toEqual(jasmine.objectContaining({
      excludedEpisodes: 2, excludedSeasons: 1, inconsistent: true, issues: 1,
    }));
    expect(view(mixed, 'Archived').results.groups.map(group => group.library)).toEqual(['Archive']);
    expect(view(individual).results.groups[0].seasons.map(season => season.number)).toEqual([1]);
    expect(view(individual).results.groups[0].seasons[0].status).toBe('issues');
    expect(view(individual).results.count).toBe(2);
    expect(view({ ...mixed, 'show/bb': 'Breaking Bad' }).results.count).toBe(4);
    expect(view(mixed, 'Breaking Bad').results.count).toBe(4);
  });

  it('keeps only inherited memberships and counts overlapping rules once per movie and library', () => {
    const scan = result([item({ collections: [{ id: 'saga', name: 'Saga' }, { id: 'other', name: 'Other' }] }),
      item({ library: 'Archive', languages: [], unknown: 'unspecified', status: 'undetermined' })]);
    const rules = { 'collection/saga': 'Saga', 'item/legacy': 'Old' };
    const filtered = (overrides = {}, extra = {}) => excludedAudio(scan,
      audioExclusions(scan, { ...rules, ...extra }, 'movie'), { ...DEFAULT_AUDIO_FILTERS, ...overrides }, 'title', 'asc');
    expect(filtered().results.groups.map(g => g.exclusion)).toEqual(['item/legacy', 'collection/saga']);
    expect(filtered({ query: 'old' }).results.groups[0].unavailable?.label).toBe('Old');
    expect(filtered({ unknown: true }).results.count).toBe(1);
    expect(filtered({ missing: 'de' }).results.count).toBe(1);
    expect(filtered({ view: 'undetermined' }).results.groups.length).toBe(1);
    const flat = filtered({ grouped: false }, { 'item/1': 'First' });
    expect(flat.results.count).toBe(2);
    expect([...flat.rules.values()].map(rules => rules.length)).toEqual([2, 2]);
  });

  it('shows collection exclusions across libraries and keeps individual and older rules separate', () => {
    const first = item({ posterUrl: '/movie', versions: [
      { ...item({ languages: ['en'] }), height: 1080 }, { ...item({ languages: ['fr'] }), height: 720 },
    ] });
    const second = item({ id: '2', library: 'Archive', collections: [{ id: 'saga', name: 'The Saga', posterUrl: '/saga' }] });
    const entries = audioExclusions(result([first, second]), {
      'collection/saga': 'The Saga', 'item/1': 'First', 'item/old': 'Old exclusion',
    }, 'movie');
    const byKey = Object.fromEntries(entries.map(entry => [entry.key, entry]));
    expect(byKey['collection/saga']).toEqual(jasmine.objectContaining({
      scope: 'collection', posterUrl: '/saga', libraries: ['Archive', 'Movies'],
    }));
    expect(byKey['collection/saga'].rows).toEqual([second, first]);
    expect(byKey['item/1'].rows[0].versions).toEqual(first.versions);
    expect(byKey['item/old'].rows).toEqual([]);
  });

  it('identifies inconsistent collections independently of compliance and of the library filter', () => {
    const scan = result([
      item({}), item({ id: '2', title: 'Second', library: 'Archive', languages: ['fr', 'ja'] }),
      item({ id: '3', title: 'Third', library: 'Archive', collections: [], languages: ['fr'] }),
    ]);
    const filtered = audioResults(scan, {
      ...DEFAULT_AUDIO_FILTERS, available: 'ja', library: 'Archive', inconsistent: true, view: 'compliant',
    }, {});
    expect(filtered.groups.length).toBe(1);
    expect(filtered.groups[0].title).toBe('The Saga');
    expect(filtered.groups[0].rows.map(row => row.title)).toEqual(['Second']);
    expect(filtered.groups[0].inconsistent).toBeTrue();
    expect(filtered.groups[0].languages).toEqual(['en', 'fr', 'ja']);
    expect(filtered.groups[0].count).toBe(2);
    expect(filtered.issues).toBe(0);
    expect(filtered.count).toBe(1);
  });

  it('filters episodes by language issue, preserves complete group view, and restores excluded episodes', () => {
    const series = { seriesId: 'series', seriesTitle: 'Example Show', season: 1, collections: [] };
    const scan = result([
      item({ ...series, title: 'Compliant', episode: 1 }),
      item({ ...series, id: '2', title: 'French missing', episode: 2,
        languages: ['en'], missing: ['fr'], missingPreferred: true, status: 'issues' }),
      item({ ...series, id: '3', title: 'Unspecified', season: 2, episode: 1,
        languages: [], unknown: 'unspecified', status: 'undetermined' }),
    ], 'tv');
    expect(audioResults(scan, DEFAULT_AUDIO_FILTERS, {}).groups[0].seasons.map(season => season.status))
      .toEqual(['issues', 'undetermined']);
    const filters = { ...DEFAULT_AUDIO_FILTERS, missingPreferred: true };
    expect(audioResults(scan, filters, {}).groups[0].seasons.map(season => season.number)).toEqual([1]);
    expect(audioResults(scan, { ...filters, view: 'all' }, {}).count).toBe(3);
    expect(audioResults(scan, { ...filters, view: 'compliant' }, {}).count).toBe(0);
    expect(audioResults(scan, filters, { 'show/series/season/1': 'Season 1' }).count).toBe(0);
    expect(audioResults(scan, filters, { 'item/2': 'French missing' }).count).toBe(0);
    expect(audioResults(scan, filters, {}).count).toBe(1);
    expect(audioResults(scan, { ...DEFAULT_AUDIO_FILTERS, missing: 'fr' }, {}).undetermined).toBe(0);
    expect(audioResults(scan, { ...DEFAULT_AUDIO_FILTERS, unknown: true }, {}).undetermined).toBe(1);
    const issuesWithUnknown = audioResults(scan, { ...DEFAULT_AUDIO_FILTERS, view: 'issues', unknown: true }, {});
    expect(issuesWithUnknown.groups[0].rows.map(row => row.id)).toEqual(['3']);
    expect(issuesWithUnknown.groups[0].status).toBe('issues');
    expect(issuesWithUnknown.issues).toBe(0);
    expect(issuesWithUnknown.undetermined).toBe(1);
    const review = audioResults(scan, { ...DEFAULT_AUDIO_FILTERS, view: 'undetermined' }, {});
    expect(review.groups[0].rows.map(row => row.id)).toEqual(['3']);
    expect(review.issues).toBe(0);
  });

  it('keeps the full collection available and counts languages within a single version', () => {
    const scan = result([item({ versions: [
      { ...item({languages: ['en']}), height: 1080 }, { ...item({languages: ['fr']}), height: 720 },
    ] }), item({id: '2', title: 'Second', languages: ['ja'],
      collections: [{id: 'saga', name: 'The Saga', posterUrl: '/collection-poster'}]})]);
    const filtered = audioResults(scan, { ...DEFAULT_AUDIO_FILTERS, languageCount: 1, available: 'en' }, {});
    expect(filtered.groups[0].rows.map(row => row.id)).toEqual(['1']);
    expect(filtered.groups[0].collectionRows.map(row => row.id)).toEqual(['1', '2']);
    expect(filtered.groups[0].posterUrl).toBe('/collection-poster');
    expect(filtered.count).toBe(1);
    expect(audioResults(scan, { ...DEFAULT_AUDIO_FILTERS, languageCount: 2 }, {}).count).toBe(0);
  });

  it('counts movies once when a movie belongs to multiple collections', () => {
    const scan = result([item({collections: [{id: 'a', name: 'A'}, {id: 'b', name: 'B'}]})]);
    const filtered = audioResults(scan, DEFAULT_AUDIO_FILTERS, {});
    expect(filtered.groups.length).toBe(2);
    expect(filtered.count).toBe(1);
  });
});

