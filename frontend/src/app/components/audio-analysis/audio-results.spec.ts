import { AudioItem, AudioResult } from '../../services/audio-analysis.service';
import { audioExclusions, audioResults, DEFAULT_AUDIO_FILTERS } from './audio-results';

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

