import { CommonModule } from '@angular/common';
import { Component, DestroyRef, inject } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { catchError, exhaustMap, forkJoin, of, Subscription, switchMap, timer } from 'rxjs';
import { TranslatePipe } from '../../pipes/translate.pipe';
import { ActiveServer, ActiveServerService } from '../../services/active-server.service';
import {
  AudioAnalysisService, AudioItem, AudioLanguage, AudioMedia, AudioProfile, AudioProgress,
  AudioResult, AudioRun, AudioSettings, AudioStatus, AudioVersion,
} from '../../services/audio-analysis.service';
import { I18nService } from '../../services/i18n.service';
import { PreferencesService } from '../../services/preferences.service';
import { ExportFormat, ExportRow, ExportService } from '../../services/export.service';
import { SortDirection } from '../../services/gap-view.service';
import {
  AudioExclusion, AudioFilters, AudioGroup, AudioSort, audioExclusions, audioItemIdentity, audioResults,
  DEFAULT_AUDIO_FILTERS, itemKey, sortAudioGroups,
} from './audio-results';
import { AudioSettingHelpComponent } from './audio-setting-help.component';
import { ResultPaginationComponent } from '../result-pagination/result-pagination.component';

type AudioDisplay = 'cards' | 'table';

@Component({
  selector: 'app-audio-analysis',
  imports: [CommonModule, FormsModule, RouterLink, TranslatePipe, AudioSettingHelpComponent, ResultPaginationComponent],
  templateUrl: './audio-analysis.component.html',
  styleUrl: './audio-analysis.component.scss',
})
export class AudioAnalysisComponent {
  private readonly destroyRef = inject(DestroyRef);
  private readonly i18n = inject(I18nService);
  private readonly preferences = inject(PreferencesService);
  private readonly exports = inject(ExportService);
  private readonly languageDisplays = {
    en: new Intl.DisplayNames('en', { type: 'language', fallback: 'none' }),
    fr: new Intl.DisplayNames('fr', { type: 'language', fallback: 'none' }),
  };
  private readonly dates = {
    en: new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'short' }),
    fr: new Intl.DateTimeFormat('fr', { dateStyle: 'medium', timeStyle: 'short' }),
  };
  private readonly discoveredLanguages = new Map<string, AudioLanguage>();
  private polling?: Subscription;
  private languageLookup?: Subscription;
  private preferredLibrary = '';

  server: ActiveServer | null = null;
  profiles: AudioProfile[] = [];
  recoverableCount = 0;
  languages: AudioLanguage[] = [];
  id = '';
  draft = this.newSettings();
  exclusions: Record<string, string> = {};
  filters: AudioFilters = { ...DEFAULT_AUDIO_FILTERS };
  result: AudioResult | null = null;
  results = this.emptyResults();
  resultLanguages: AudioLanguage[] = [];
  display: AudioDisplay = 'table';
  sort: AudioSort = 'title';
  sortDirection: SortDirection = 'asc';
  progress: AudioProgress | null = null;
  lastRun: AudioRun | null = null;
  page = 1;
  readonly pageSize = 50;
  loading = true;
  busy = false;
  initialized = false;
  confirmDelete = false;
  editing = false;
  showFilters = false;
  error = '';
  showExclusions = false;
  exclusionEntries: AudioExclusion[] = [];
  exclusionPage = 1;
  exclusionQuery = '';
  languageSearch = '';
  languageMatches: AudioLanguage[] = [];
  languageSearchStatus = '';
  readonly openGroups = new Set<string>();
  readonly openSeasons = new Set<string>();
  readonly openExclusionDetails = new Set<string>();
  readonly completeCollections = new Set<string>();

  constructor(private active: ActiveServerService, private api: AudioAnalysisService) {
    forkJoin({
      server: this.active.getActive(),
      preferences: this.preferences.load().pipe(catchError(() => of(null))),
    }).pipe(takeUntilDestroyed(this.destroyRef)).subscribe(({ server, preferences }) => {
      this.server = server;
      this.preferredLibrary = preferences?.defaultLibrary ?? '';
      if (!server) {
        this.loading = false;
        return;
      }
      this.api.profiles(server.source).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
        next: data => {
          this.profiles = data.profiles;
          this.recoverableCount = data.recoverableCount ?? 0;
          this.languages = data.languages;
          this.initialized = true;
          const storedId = this.readStorage<string>(this.serverKey());
          this.select(data.profiles.find(profile => profile.id === storedId)?.id ?? data.profiles[0]?.id ?? '');
        },
        error: error => this.report(error),
      });
    });
  }

  recoverProfiles() {
    if (!this.server || this.busy || !this.recoverableCount) return;
    this.busy = true;
    this.error = '';
    this.api.recoverProfiles(this.server.source).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: ({ profiles }) => {
        this.busy = false;
        this.recoverableCount = 0;
        this.profiles = [...this.profiles, ...profiles].sort((left, right) => left.name.localeCompare(right.name));
        if (!this.id && profiles.length) this.select(profiles[0].id);
      },
      error: () => {
        this.busy = false;
        this.error = 'audio.recoveryFailed';
      },
    });
  }

  get libraries() {
    return this.librariesFor(this.draft.kind);
  }

  get selectedProfile() {
    return this.profiles.find(profile => profile.id === this.id);
  }

  get languageChoices(): AudioLanguage[] {
    const choices = this.languageSearch.trim().length >= 2 ? this.languageMatches : this.languages;
    const selected = [this.draft.preferred, ...this.draft.required].filter((code): code is string => !!code);
    const codes = new Set([...choices.map(language => language.code), ...selected]);
    return this.localizedLanguages(codes);
  }

  get canSave(): boolean {
    return this.initialized && !!this.draft.name.trim() && this.draft.libraries.length > 0
      && Number.isInteger(this.draft.minimum) && this.draft.minimum >= 1 && this.draft.minimum <= 100;
  }

  get matchingExclusions(): AudioExclusion[] {
    const query = this.exclusionQuery.trim().toLocaleLowerCase();
    if (!query) return this.exclusionEntries;
    return this.exclusionEntries.filter(entry => [
      this.exclusionLabel(entry), ...entry.libraries, ...entry.rows.flatMap(item => [item.title, item.seriesTitle || '']),
    ].some(value => value.toLocaleLowerCase().includes(query)));
  }

  get advancedFilterCount(): number {
    const filters = this.filters;
    return [filters.library, filters.available, filters.missing, filters.languageCount !== null,
      filters.missingPreferred, filters.monolingual, filters.multilingualWithoutPreferred,
      filters.unknown, filters.inconsistent, this.result?.settings.kind === 'movie' && !filters.grouped]
      .filter(Boolean).length;
  }

  get hasFilters(): boolean {
    return !!(this.advancedFilterCount || this.filters.query || this.filters.view !== DEFAULT_AUDIO_FILTERS.view);
  }

  get pageCount(): number {
    return Math.max(1, Math.ceil(this.results.groups.length / this.pageSize));
  }

  get firstEntry(): number {
    return (this.page - 1) * this.pageSize + 1;
  }

  get lastEntry(): number {
    return Math.min(this.page * this.pageSize, this.results.groups.length);
  }

  get pageGroups(): AudioGroup[] {
    return this.results.groups.slice(this.firstEntry - 1, this.lastEntry);
  }

  select(id: string): void {
    this.polling?.unsubscribe();
    this.id = id;
    this.editing = !id;
    this.showFilters = false;
    this.error = '';
    this.result = null;
    this.progress = null;
    this.lastRun = null;
    this.page = 1;
    this.exclusions = {};
    this.exclusionEntries = [];
    this.findLanguages('');
    this.showExclusions = false;
    this.exclusionPage = 1;
    this.exclusionQuery = '';
    this.confirmDelete = false;
    this.openGroups.clear();
    this.openSeasons.clear();
    this.openExclusionDetails.clear();
    this.completeCollections.clear();
    this.draft = this.newSettings(this.selectedProfile);
    this.filters = id ? { ...DEFAULT_AUDIO_FILTERS, ...this.readStorage<AudioFilters>(this.filterKey()) }
      : { ...DEFAULT_AUDIO_FILTERS };
    const layout = id ? this.readStorage<{ display: AudioDisplay; sort: AudioSort; direction: SortDirection }>(this.layoutKey()) : null;
    this.display = layout?.display === 'cards' ? 'cards' : 'table';
    this.sort = layout?.sort === 'library' || layout?.sort === 'year' || layout?.sort === 'issues' ? layout.sort : 'title';
    this.sortDirection = layout?.direction === 'desc' ? 'desc' : 'asc';
    this.rebuild();
    this.loading = !!id;
    if (id) {
      this.writeStorage(this.serverKey(), id);
      this.fetchStatus(id, true);
    }
  }

  setKind(kind: AudioMedia): void {
    const oldDefaults = this.starterLibrary(this.draft.kind);
    const nextDefaults = this.starterLibrary(kind);
    if (!this.draft.name.trim() || this.draft.name === oldDefaults.name) this.draft.name = nextDefaults.name;
    this.draft.kind = kind;
    this.draft.libraries = nextDefaults.libraries;
  }

  toggleLibrary(name: string): void {
    this.draft.libraries = this.draft.libraries.includes(name)
      ? this.draft.libraries.filter(library => library !== name) : [...this.draft.libraries, name];
  }

  addRequired(code: string): void {
    if (code && !this.draft.required.includes(code)) this.draft.required = [...this.draft.required, code];
  }

  findLanguages(value: string): void {
    this.languageSearch = value;
    this.languageLookup?.unsubscribe();
    this.languageMatches = [];
    this.languageSearchStatus = '';
    const query = value.trim();
    if (!this.server || query.length < 2) return;
    const source = this.server.source;
    this.languageSearchStatus = 'audio.searching';
    this.languageLookup = timer(200).pipe(
      switchMap(() => this.api.searchLanguages(source, query)), takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: languages => {
        for (const language of languages) this.discoveredLanguages.set(language.code, language);
        const local = this.languages.filter(language =>
          this.languageName(language.code).toLocaleLowerCase(this.i18n.language)
            .includes(query.toLocaleLowerCase(this.i18n.language)));
        this.languageMatches = [...languages, ...local];
        this.languageSearchStatus = this.languageMatches.length ? '' : 'audio.noLanguagesFound';
      },
      error: () => this.languageSearchStatus = 'audio.languageSearchFailed',
    });
  }

  removeRequired(value: string): void {
    this.draft.required = this.draft.required.filter(code => code !== value);
  }

  setSchedule(preset: string): void {
    this.draft.schedule = preset ? {
      hour: 4, minute: 0, day: 'mon', zone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
      ...this.draft.schedule, preset,
    } : null;
  }

  save(startScan = false): void {
    if (!this.server || !this.canSave || this.busy) return;
    this.busy = true;
    this.error = '';
    const source = this.server.source;
    this.api.save(source, this.draft, this.id)
      .pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: profile => {
        this.profiles = [...this.profiles.filter(existing => existing.id !== profile.id), profile]
          .sort((a, b) => a.name.localeCompare(b.name));
        this.id = profile.id;
        this.draft = this.newSettings(profile);
        this.exclusions = profile.exclusions;
        this.writeStorage(this.serverKey(), this.id);
        if (startScan) {
          this.startScan(profile);
        } else {
          this.busy = false;
          this.editing = false;
        }
      },
      error: error => this.report(error),
    });
  }

  runSavedScan(): void {
    const profile = this.selectedProfile;
    if (profile && !this.busy && !this.progress && !this.loading) this.startScan(profile);
  }

  private startScan(profile: AudioProfile): void {
    if (!this.server) return;
    this.busy = true;
    this.error = '';
    this.api.scan(this.server.source, profile.id).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: () => {
        this.busy = false;
        this.editing = false;
        this.progress = { processed: 0, total: profile.libraries.length, library: '', itemsProcessed: 0,
          libraryItemsProcessed: 0, libraryItemsTotal: null, cancelling: false, phase: 'library' };
        this.watchProgress(profile.id, true);
      },
      error: error => this.report(error),
    });
  }

  cancelScan(): void {
    if (!this.server || !this.progress || this.progress.cancelling || this.busy) return;
    this.busy = true;
    this.api.cancel(this.server.source, this.id).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: () => {
        if (this.progress) this.progress = { ...this.progress, cancelling: true };
        this.busy = false;
      },
      error: error => {
        this.busy = false;
        this.error = error.error?.errorKey || 'audio.error.request';
      },
    });
  }

  deleteProfile(): void {
    if (!this.server || !this.id || this.busy || this.progress) return;
    this.busy = true;
    this.api.remove(this.server.source, this.id).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: () => {
        this.profiles = this.profiles.filter(profile => profile.id !== this.id);
        this.busy = false;
        this.select(this.profiles[0]?.id ?? '');
      },
      error: error => this.report(error),
    });
  }

  setExclusion(key: string, excluded: boolean): void {
    if (!this.server || this.busy) return;
    const id = this.id;
    this.busy = true;
    this.error = '';
    this.api.exclude(this.server.source, id, key, excluded).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: exclusions => {
        this.busy = false;
        if (this.id !== id) return;
        this.exclusions = exclusions;
        this.refreshExclusions();
        this.rebuild();
      },
      error: error => {
        this.busy = false;
        if (this.id === id) this.report(error);
      },
    });
  }

  changeFilters(): void {
    this.writeStorage(this.filterKey(), this.filters);
    this.page = 1;
    this.completeCollections.clear();
    this.rebuild();
  }

  clearLanguageCount(input: HTMLInputElement): void {
    this.filters.languageCount = null;
    this.changeFilters();
    input.focus();
  }

  setDisplay(display: AudioDisplay): void {
    this.display = display;
    this.saveLayout();
  }

  setSort(sort: AudioSort): void {
    this.sort = sort;
    this.sortDirection = sort === 'issues' ? 'desc' : 'asc';
    this.applySort();
  }

  toggleSortDirection(): void {
    this.sortDirection = this.sortDirection === 'asc' ? 'desc' : 'asc';
    this.applySort();
  }

  private applySort(): void {
    sortAudioGroups(this.results.groups, this.sort, this.sortDirection);
    this.page = 1;
    this.completeCollections.clear();
    this.saveLayout();
  }

  private saveLayout(): void {
    if (this.id) this.writeStorage(this.layoutKey(), { display: this.display, sort: this.sort, direction: this.sortDirection });
  }

  async exportResults(format: ExportFormat): Promise<void> {
    const scanned = this.result;
    if (!scanned || !this.results.count) return;
    const items = new Map<string, AudioItem>();
    for (const group of this.results.groups) {
      for (const item of group.rows) items.set(audioItemIdentity(item), item);
    }
    const rows = [...items.values()].map(item => this.exportRow(item, scanned.settings.kind));
    try {
      await this.exports.exportRows(rows, format, 'gaps-audio', this.i18n.translate('nav.audio'));
    } catch {
      this.error = 'audio.exportFailed';
    }
  }

  private exportRow(item: AudioItem, kind: AudioMedia): ExportRow {
    const t = (key: string) => this.i18n.translate(key);
    const rows: ExportRow = { [t('audio.titleColumn')]: item.title, [t('common.year')]: item.year ?? '',
      [t('common.library')]: item.library };
    if (kind === 'tv') {
      rows[t('common.tvShow')] = item.seriesTitle ?? '';
      rows[t('audio.seasonColumn')] = item.season ?? '';
      rows[t('audio.episodeColumn')] = item.episode ?? '';
    } else {
      rows[t('audio.collection')] = item.collections.map(collection => collection.name).filter(Boolean).join(', ');
    }
    rows[t('audio.audioColumn')] = item.versions?.length
      ? item.versions.map((version, index) => {
        const label = this.i18n.translate('audio.version', { number: index + 1 });
        const resolution = version.height ? ` (${version.height}p)` : '';
        return `${label}${resolution}: ${this.languageNames(version.languages) || t('audio.noKnownLanguage')} (${t('audio.' + version.status)})`;
      }).join(' | ')
      : this.languageNames(item.languages) || t('audio.noKnownLanguage');
    rows[t('common.status')] = t('audio.' + item.status);
    rows[t('audio.detailsColumn')] = this.detail(item);
    return rows;
  }

  goToPage(page: number, anchor: HTMLElement): void {
    this.page = Math.min(Math.max(page, 1), this.pageCount);
    this.completeCollections.clear();
    anchor.scrollIntoView({ block: 'start' });
  }

  toggleGroup(key: string): void {
    this.completeCollections.delete(key);
    this.toggle(this.openGroups, key);
  }

  collectionItems(group: AudioGroup): AudioItem[] {
    return this.completeCollections.has(group.key) ? group.collectionRows : group.rows;
  }

  resetFilters(): void {
    this.filters = { ...DEFAULT_AUDIO_FILTERS };
    this.changeFilters();
  }

  toggle(set: Set<string>, key: string): void {
    if (set.has(key)) set.delete(key);
    else set.add(key);
  }

  itemKey(item: AudioItem): string {
    return itemKey(item);
  }

  audioKey(item: AudioItem): string {
    return audioItemIdentity(item);
  }

  languageNames(codes: string[]): string {
    return codes.map(code => this.languageName(code)).join(', ');
  }

  languageName(code: string): string {
    const catalogName = this.languages.find(language => language.code === code)?.name
      ?? this.discoveredLanguages.get(code)?.name;
    const name = this.languageDisplays[this.i18n.language].of(code);
    return (this.i18n.language === 'fr' ? name ?? catalogName : catalogName ?? name)
      ?? this.i18n.translate('audio.unknownLanguage');
  }

  scanDate(value: string): string {
    return this.dates[this.i18n.language].format(new Date(value));
  }

  resultCountKey(kind: AudioMedia, count: number): string {
    if (kind === 'tv') return count === 1 ? 'audio.episodeCount' : 'audio.episodesCount';
    return count === 1 ? 'audio.movieCount' : 'audio.moviesCount';
  }

  groupTitle(group: AudioGroup): string {
    return group.title || this.i18n.translate(group.exclusion.startsWith('collection/')
      ? 'audio.unnamedCollection' : 'audio.unknownShow');
  }

  seasonName(number: number | null): string {
    return this.i18n.translate(number === null ? 'audio.unknownSeason' : number === 0 ? 'audio.specials' : 'audio.season',
      { number: number ?? '' });
  }

  exclusionLabel({ key, label, scope, rows }: AudioExclusion): string {
    if (scope === 'season') {
      const season = key.split('/').at(-1);
      const title = label.replace(/ · (Season \d+|Unknown season)$/, '');
      return (title || this.i18n.translate('audio.unknownShow')) + ' · '
        + this.seasonName(season === 'unknown' ? null : Number(season));
    }
    const fallback = scope === 'show' ? 'audio.unknownShow' : scope === 'collection' ? 'audio.unnamedCollection' : 'audio.untitled';
    const title = label || this.i18n.translate(fallback);
    const episode = scope === 'episode' ? rows[0] : undefined;
    return episode?.seriesTitle ? [episode.seriesTitle, this.seasonName(episode.season), title].join(' · ') : title;
  }

  private localizedLanguages(codes: Set<string>): AudioLanguage[] {
    return [...codes].map(code => ({ code, name: this.languageName(code) }))
      .sort((a, b) => a.name.localeCompare(b.name, this.i18n.language));
  }

  detail(item: AudioVersion): string {
    const details = [];
    if (item.missing.length) details.push(this.i18n.translate('audio.missingNames', { names: this.languageNames(item.missing) }));
    if (item.belowMinimum) {
      const criteria = this.result!.settings;
      const required = Math.max(criteria.minimum, criteria.multilingual ? 2 : 1);
      details.push(this.i18n.translate(required === 2 && item.languages.length === 1
        ? 'audio.notMultilingual' : 'audio.needsLanguages', { count: required }));
    }
    if (item.unknown) details.push(this.i18n.translate(item.unknown === 'unavailable'
      ? 'audio.metadataUnavailable' : 'audio.unspecifiedLanguage'));
    return details.join(' · ');
  }

  private fetchStatus(id: string, restoreDraft = false): void {
    if (!this.server) return;
    this.api.status(this.server.source, id).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: state => {
        if (this.id !== id) return;
        this.receive(state);
        if (restoreDraft) this.draft = this.newSettings(state.profile);
        this.watchProgress(id, !!state.progress);
      },
      error: error => { if (this.id === id) this.report(error); },
    });
  }

  private receive(state: AudioStatus): void {
    this.progress = state.progress;
    this.lastRun = state.lastRun ?? state.profile.lastRun ?? null;
    this.error = state.errorKey || (state.error ? 'audio.error.read' : '');
    this.exclusions = state.profile.exclusions;
    if (this.result?.completedAt !== state.result?.completedAt) this.completeCollections.clear();
    this.result = state.result;
    this.loading = false;
    this.profiles = this.profiles.map(profile => profile.id === state.profile.id ? state.profile : profile);
    for (const language of state.languageLabels ?? []) this.discoveredLanguages.set(language.code, language);
    const codes = new Set(state.result?.rows.flatMap(item => item.languages) ?? []);
    this.resultLanguages = this.localizedLanguages(codes);
    this.refreshExclusions();
    this.rebuild();
  }

  private watchProgress(id: string, active: boolean): void {
    if (!this.server) return;
    const source = this.server.source;
    this.polling?.unsubscribe();
    this.polling = timer(active ? 500 : 12000, active ? 1500 : 12000).pipe(
      exhaustMap(() => this.api.progress(source, id).pipe(catchError(() => of(null)))), takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: state => {
        if (!state) return;
        this.progress = state.progress;
        if (!!state.progress !== active || state.lastRun?.completedAt !== this.lastRun?.completedAt) {
          this.polling?.unsubscribe();
          this.fetchStatus(id);
        }
      },
      error: error => this.report(error),
    });
  }

  private rebuild(): void {
    this.results = this.result ? audioResults(this.result, this.filters, this.exclusions, this.sort, this.sortDirection) : this.emptyResults();
    this.page = Math.min(this.page, this.pageCount);
  }

  private refreshExclusions(): void {
    this.exclusionEntries = audioExclusions(this.result, this.exclusions, this.result?.settings.kind ?? this.draft.kind);
    this.exclusionPage = Math.min(this.exclusionPage, Math.max(1, Math.ceil(this.matchingExclusions.length / this.pageSize)));
  }

  private emptyResults(): ReturnType<typeof audioResults> {
    return { groups: [], count: 0, issues: 0, undetermined: 0 };
  }

  private newSettings(profile?: AudioProfile): AudioSettings {
    if (!profile) {
      const tvLibraries = this.librariesFor('tv');
      const kind = tvLibraries.length && (!this.librariesFor('movie').length
        || tvLibraries.some(library => library.title === this.preferredLibrary)) ? 'tv' : 'movie';
      return { ...this.starterLibrary(kind), kind, preferred: null, required: [], minimum: 1,
        multilingual: false, schedule: null };
    }
    const { name, kind, libraries, preferred, required, minimum, multilingual, schedule } = profile;
    return { name, kind, libraries: [...libraries], preferred,
      required: [...required], minimum, multilingual,
      schedule: schedule ? { ...schedule } : null };
  }

  private librariesFor(kind: AudioMedia) {
    const types = kind === 'movie' ? ['movie', 'movies'] : ['show', 'tvshows'];
    return this.server?.libraries.filter(library => types.includes(library.type)) ?? [];
  }

  private starterLibrary(kind: AudioMedia): Pick<AudioSettings, 'name' | 'libraries'> {
    const libraries = this.librariesFor(kind);
    const commonNames = kind === 'movie' ? ['movies', 'films'] : ['tv shows', 'tv', 'series', 'séries', 'séries tv'];
    const library = libraries.find(entry => entry.title === this.preferredLibrary)
      ?? libraries.find(entry => commonNames.includes(entry.title.trim().toLowerCase())) ?? libraries[0];
    return library ? { name: library.title, libraries: [library.title] }
      : { name: this.i18n.translate(kind === 'movie' ? 'discovery.movies' : 'discovery.tvShows'), libraries: [] };
  }

  private report(error: { error?: { errorKey?: string } }): void {
    this.error = error.error?.errorKey || 'audio.error.request';
    this.loading = false;
    this.busy = false;
    this.progress = null;
  }

  private serverKey(): string {
    return 'gaps2.audio-profile.' + JSON.stringify([this.server?.source, this.server?.server]);
  }

  private filterKey(): string {
    return 'gaps2.audio-filters.' + this.id;
  }

  private layoutKey(): string {
    return 'gaps2.audio-layout.' + this.id;
  }

  private readStorage<T>(key: string): T | null {
    try { return JSON.parse(localStorage.getItem(key) ?? 'null') as T | null; } catch { return null; }
  }

  private writeStorage(key: string, value: unknown): void {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage may be unavailable */ }
  }
}

