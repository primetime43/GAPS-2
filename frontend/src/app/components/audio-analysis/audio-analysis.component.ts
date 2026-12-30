import { OrphanCleanupComponent } from '../orphan-cleanup/orphan-cleanup.component';
import { confirmationMode } from '../../services/exclusion-confirmations';
import { collectionName } from '../../i18n/collection-name';
import { CommonModule } from '@angular/common';
import { Component, DestroyRef, inject } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { catchError, exhaustMap, forkJoin, of, Subscription, switchMap, timeout, timer } from 'rxjs';
import { ConfirmModalComponent } from '../confirm-modal/confirm-modal.component';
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
  DEFAULT_AUDIO_FILTERS, excludedAudio, expandInlineEpisodes, itemKey, sortAudioGroups,
} from './audio-results';
import { AudioSettingHelpComponent } from './audio-setting-help.component';
import { CardLoaderComponent, CARD_BATCH_SIZE } from '../result-pagination/card-loader.component';
import { PageRead } from '../result-pagination/page-read-retry';
import { ResultSearch } from '../result-pagination/result-search';
import { ResultPaginationComponent } from '../result-pagination/result-pagination.component';
import { ResultLoadingComponent } from '../result-pagination/result-loading.component';
import { ScanActionComponent, ScanPanelComponent } from '../scan-panel/scan-panel.component';

type AudioSeason = AudioGroup['seasons'][number];
type AudioScopes = Record<string, { libraries: string[]; count: number }>;
type AudioDisplay = 'cards' | 'table';

@Component({
  host: { '(input)': 'resultSearch.commit($event)', '(keydown.enter)': 'resultSearch.commit($event)' },
  selector: 'app-audio-analysis',
  imports: [CommonModule, FormsModule, RouterLink, OrphanCleanupComponent, ConfirmModalComponent, TranslatePipe,
    AudioSettingHelpComponent, ResultPaginationComponent, ResultLoadingComponent, CardLoaderComponent, ScanActionComponent, ScanPanelComponent],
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
  private lastGrouping: AudioFilters['grouped'] = true;
  private readonly scanView = this.newView();
  private excludedView = this.newView();
  private itemRules = new Map<string, AudioExclusion[]>();
  pendingCollection: { key: string; exclude: boolean; message: string } | null = null;

  private newView() {
    return {
      filters: { ...DEFAULT_AUDIO_FILTERS }, sort: 'title' as AudioSort, direction: 'asc' as SortDirection,
      loadedGrouped: true, total: 0, unavailable: false, page: 1, cardLimit: CARD_BATCH_SIZE, results: this.emptyResults(), open: new Set<string>(), seasons: new Set<string>(),
      collapsed: new Set<string>(), complete: new Set<string>(),
    };
  }

  episodeNumber(item: AudioItem): string {
    if (item.episode === null) return '';
    const season = item.season === null ? '' : 'S' + String(item.season).padStart(2, '0');
    return season + 'E' + String(item.episode).padStart(2, '0');
  }

  showSummary(group: AudioGroup): string {
    const count = (n: number) => this.i18n.translate(this.resultCountKey('tv', n), { count: n });
    if (this.showExclusions && !this.isExcluded(group.exclusion)) {
      const parts: string[] = [];
      if (group.excludedEpisodes) parts.push(count(group.excludedEpisodes));
      if (group.excludedSeasons) parts.push(this.i18n.translate(group.excludedSeasons === 1
        ? 'audio.oneSeasonRule' : 'audio.seasonRules', { count: group.excludedSeasons }));
      return parts.join(' · ');
    }
    const shown = group.shown ?? group.rows.length;
    return shown === group.count ? count(group.count)
      : this.i18n.translate('audio.shownEpisodes', { shown, total: group.count });
  }

  get rangeLabel(): string {
    if (this.snapshotId ? this.view.unavailable : this.results.groups.some(group => group.unavailable)) return 'pagination.range';
    if (this.result?.settings.kind === 'tv') return this.grouped ? 'pagination.shows' : 'audio.episodeRange';
    if (!this.grouped) return 'audio.movieRange';
    if (this.snapshotId) return this.totalGroups === this.results.collections ? 'audio.collectionRange' : 'audio.groupRange';
    return this.results.groups.every(group => group.exclusion.startsWith('collection/'))
      ? 'audio.collectionRange' : 'audio.groupRange';
  }

  get grouped(): boolean {
    return this.filters.grouped === true || this.filters.inconsistent;
  }

  get standaloneOnly(): boolean {
    return !this.grouped && this.filters.grouped === 'standalone';
  }

  setGrouped(grouped: AudioFilters['grouped']): void {
    if (this.filters.grouped === grouped || this.filters.inconsistent) return;
    this.filters.grouped = grouped;
    this.changeFilters();
  }

  get expandableGroups(): AudioGroup[] {
    return this.pageGroups.filter(group => !group.unavailable &&
      (this.result?.settings.kind === 'tv' || group.exclusion.startsWith('collection/')));
  }

  get anyGroupOpen(): boolean {
    return this.expandableGroups.some(group => this.display === 'table' && this.result?.settings.kind === 'movie'
      ? !this.collapsedCollections.has(group.key) : this.openGroups.has(group.key));
  }

  togglePageGroups(): void {
    const collapse = this.anyGroupOpen;
    for (const { key } of this.expandableGroups) {
      this.completeCollections.delete(key);
      if (collapse) {
        this.openGroups.delete(key);
        this.collapsedCollections.add(key);
      } else {
        this.openGroups.add(key);
        this.collapsedCollections.delete(key);
      }
    }
  }

  collectionNames(item: AudioItem): string {
    return item.collections.map(collection => collectionName(collection.name || '') || this.i18n.translate('audio.unnamedCollection')).join(', ');
  }

  private get view() { return this.showExclusions ? this.excludedView : this.scanView; }
  get filters() { return this.view.filters; }
  get sort() { return this.view.sort; }
  get sortDirection() { return this.view.direction; }
  get results() { return this.view.results; }
  get page() { return this.view.page; }
  get completeCollections() { return this.view.complete; }
  get collapsedCollections() { return this.view.collapsed; }

  isExcluded(key: string): boolean {
    return Object.hasOwn(this.exclusions, key);
  }

  rulesFor(item: AudioItem): AudioExclusion[] {
    if (this.snapshotId) return (item as AudioItem & { rules?: AudioExclusion[] }).rules ?? [];
    return this.itemRules.get(audioItemIdentity(item)) ?? [];
  }

  requestCollection(key: string, title: string, exclude: boolean): void {
    if (this.snapshotId) {
      this.lookupScope(key, (libs, count) => this.confirmScope(key, title, exclude, libs, count));
      return;
    }
    const rows = this.result?.rows.filter(item => item.collections.some(c => 'collection/' + c.id === key)) ?? [];
    const sources = [...new Set(rows.map(item => item.library))];
    this.confirmScope(key, title, exclude, sources, rows.length);
  }

  private confirmScope(key: string, title: string, exclude: boolean, sources: string[], size: number): void {
    if (confirmationMode('audioMovies') === 'off' && sources.length === 1) {
      this.applyExclusion(key, exclude);
      return;
    }
    const libraries = sources.sort().join(', ');
    const count = this.i18n.translate(this.resultCountKey('movie', size), { count: size });
    const scope = size ? count + ' · ' + libraries : this.i18n.translate('audio.metadataUnavailable');
    const message = this.i18n.translate(exclude ? 'audio.excludeScope' : 'audio.restoreScope',
      { name: title, scope, profile: this.selectedProfile?.name ?? '' });
    this.pendingCollection = { key, exclude, message };
  }

  confirmCollection(): void {
    const action = this.pendingCollection;
    this.pendingCollection = null;
    if (action) this.applyExclusion(action.key, action.exclude);
  }

  toggleCollection(key: string): void {
    this.completeCollections.delete(key);
    this.toggle(this.collapsedCollections, key);
    if (this.collapsedCollections.has(key)) this.openGroups.delete(key);
    else this.openGroups.add(key);
  }

  result: AudioResult | null = null;
  resultLanguages: AudioLanguage[] = [];
  display: AudioDisplay = 'table';
  progress: AudioProgress | null = null;
  protected get manualScan(): boolean {
    return this.progress?.trigger === 'manual';
  }
  lastRun: AudioRun | null = null;
  readonly pageSize = 50;
  loading = true;
  busy = false;
  initialized = false;
  confirmDelete = false;
  editing = false;
  showFilters = false;
  error = '';
  private snapshotId?: string;
  protected refreshingSnapshot = false;
  private pageRequest?: Subscription;
  private statusRequest?: Subscription;
  private scopes: AudioScopes = {};
  private childRequests = new Subscription();
  readonly fetching = new Set<AudioGroup | AudioSeason>();
  protected readonly detailReads = new WeakMap<AudioGroup | AudioSeason, PageRead>();
  protected readonly nextPage = new PageRead();
  protected readonly resultSearch = new ResultSearch();
  protected pageFailed = false;
  cleanup?: { total: number; version: string; automatic: boolean };
  protected inFlight = false;
  private firstPagePending = false;

  protected get openingProfile(): boolean {
    return this.loading || (this.firstPagePending && this.inFlight);
  }

  protected get replacingGroups(): boolean {
    return !!this.snapshotId && this.view.loadedGrouped !== this.grouped;
  }

  cleanOrphans(version: string): void {
    if (!this.server || !this.snapshotId || this.busy || this.inFlight) return;
    this.beginSnapshotRefresh();
    const id = this.id;
    this.api.cleanOrphans(this.server.source, id, version, this.filters.query, this.snapshotId)
      .pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
        next: () => {
          if (id === this.id) this.fetchStatus(id);
        },
        error: () => {
          if (id === this.id) this.fetchStatus(id, false, 'cleanup.changed');
        },
      });
  }
  private excluded = false;

  get showExclusions() { return this.excluded; }
  set showExclusions(value: boolean) {
    if (value === this.excluded) return;
    this.excluded = value;
    if (this.snapshotId) this.loadPage();
  }

  get totalGroups() {
    return this.snapshotId ? this.view.total : this.results.groups.length;
  }

  private query(page = 1) {
    const inline = this.display === 'table';
    const kind = this.result?.settings.kind;
    return { inline, compact: inline && kind === 'tv', kind, filters: { ...this.filters }, page, display: this.display, excluded: this.showExclusions,
      sort: this.sort, direction: this.sortDirection, snapshotId: this.snapshotId };
  }

  private cancelPage(): void {
    this.pageRequest?.unsubscribe();
    this.childRequests.unsubscribe();
    this.childRequests = new Subscription();
    this.fetching.clear();
    this.inFlight = false;
  }

  // Exclusions change the page token. Accept view changes during the write
  // and query only the latest view when the replacement token arrives.
  private beginSnapshotRefresh(): void {
    this.cancelPage();
    this.statusRequest?.unsubscribe();
    this.polling?.unsubscribe();
    this.busy = true;
    this.refreshingSnapshot = true;
    this.inFlight = true;
  }

  private endSnapshotRefresh(): void {
    if (!this.refreshingSnapshot) return;
    this.refreshingSnapshot = false;
    this.busy = false;
    this.inFlight = false;
  }

  private pageError(error: { error?: { errorKey?: string } }, child?: AudioGroup | AudioSeason): void {
    if (child) this.fetching.delete(child);
    else this.inFlight = false;
    if (error.error?.errorKey === 'audio.error.exclusionMissing') {
      this.pendingCollection = null;
      this.beginSnapshotRefresh();
      this.fetchStatus(this.id);
    } else {
      if (!child) this.pageFailed = true;
      this.error = error.error?.errorKey || 'audio.error.request';
    }
  }

  protected loadPage(append = false, typing = false): void {
    if (!this.server || !this.snapshotId || this.manualScan || this.refreshingSnapshot || (append && this.inFlight)) return;
    const view = this.view;
    if (!append) this.cancelPage();
    this.pageFailed = false;
    this.inFlight = true;
    this.error = '';
    const grouped = this.grouped;
    const page = this.display === 'table' ? view.page : append ? view.cardLimit / CARD_BATCH_SIZE + 1 : 1;
    this.pageRequest = this.api.resultsPage<ReturnType<typeof audioResults> & {
      cleanup?: { total: number; version: string; automatic: boolean };
      page: number; total: number; unavailable: boolean; codes: string[]; scopes: AudioScopes;
    }>(this.server.source, this.id, this.query(page)).pipe(
      this.resultSearch.wait(typing), this.nextPage.track(append), takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: data => {
        this.inFlight = false;
        this.firstPagePending = false;
        this.scopes = append ? { ...this.scopes, ...data.scopes } : data.scopes;
        this.cleanup = data.cleanup;
        view.loadedGrouped = grouped;
        view.total = data.total;
        view.unavailable = data.unavailable;
        if (this.display === 'table') view.page = data.page;
        else view.cardLimit = data.page * CARD_BATCH_SIZE;
        expandInlineEpisodes(data.groups);
        if (append && data.page === page) data.groups = [...view.results.groups, ...data.groups];
        view.results = data;
        for (const group of data.groups) this.restoreSeasons(group);
        const settings = this.result!.settings;
        const codes = new Set([...data.codes, ...settings.required]);
        if (settings.preferred) codes.add(settings.preferred);
        this.resultLanguages = this.localizedLanguages(codes);
      },
      error: error => this.pageError(error),
    });
  }

  private restoreSeasons(group: AudioGroup): void {
    for (const season of group.seasons) {
      if (!season.rows.length && this.openSeasons.has(group.key + season.key)) this.moreTv(group, season);
    }
  }

  toggleSeason(group: AudioGroup, season: AudioSeason): void {
    const key = group.key + season.key;
    this.toggle(this.openSeasons, key);
    if (this.openSeasons.has(key) && !season.rows.length) this.moreTv(group, season);
  }

  moreSeasons(group: AudioGroup): boolean {
    return !!this.snapshotId
      && group.seasons.reduce((sum, s) => sum + (s.count ?? s.rows.length), 0) < (group.shown ?? 0);
  }

  moreTv(group: AudioGroup, season?: AudioSeason): void {
    const target = season ?? group;
    if (!this.server || !this.snapshotId || this.refreshingSnapshot || !this.grouped || this.fetching.has(target)) return;
    this.error = '';
    this.fetching.add(target);
    const read = new PageRead();
    this.detailReads.set(target, read);
    const cursor = season ? { season: season.number, offset: season.rows.length } : { offset: group.seasons.length };
    this.childRequests.add(this.api.resultsPage<{ rows: AudioItem[]; seasons: AudioSeason[]; scopes: AudioScopes }>(
      this.server.source, this.id, { ...this.query(), group: group.key, ...cursor },
    ).pipe(read.track(), takeUntilDestroyed(this.destroyRef)).subscribe({
      next: data => {
        Object.assign(this.scopes, data.scopes);
        this.fetching.delete(target);
        if (season) season.rows.push(...data.rows);
        else {
          group.seasons.push(...data.seasons);
          this.restoreSeasons(group);
        }
      },
      error: error => this.pageError(error, target),
    }));
  }

  needsChildren(group: AudioGroup): boolean {
    const total = this.completeCollections.has(group.key) ? group.count : group.shown ?? group.rows.length;
    return !!this.snapshotId && this.result?.settings.kind === 'movie'
      && this.collectionItems(group).length < total;
  }

  moreChildren(group: AudioGroup): void {
    if (!this.server || this.refreshingSnapshot || this.fetching.has(group) || !this.needsChildren(group)) return;
    this.error = '';
    const items = this.collectionItems(group);
    const complete = this.completeCollections.has(group.key);
    this.fetching.add(group);
    const read = new PageRead();
    this.detailReads.set(group, read);
    this.childRequests.add(this.api.resultsPage<{ rows: AudioItem[]; scopes: AudioScopes }>(this.server.source, this.id, {
      ...this.query(), group: group.key, complete, offset: items.length,
    }).pipe(read.track(), takeUntilDestroyed(this.destroyRef)).subscribe({
      next: data => {
        Object.assign(this.scopes, data.scopes);
        this.fetching.delete(group);
        items.push(...data.rows);
      },
      error: error => this.pageError(error, group),
    }));
  }

  private lookupScope(key: string, callback: (libraries: string[], count: number) => void): void {
    if (!this.server) return;
    const scope = this.scopes[key];
    if (scope) callback([...scope.libraries], scope.count);
  }

  private downloadResults(format: ExportFormat): void {
    if (!this.server) return;
    const columns = ['audio.titleColumn', 'common.year', 'common.library', 'audio.collection', 'audio.audioColumn',
      'common.status', 'audio.detailsColumn'];
    if (this.result?.settings.kind === 'tv') {
      columns.splice(3, 1, 'common.tvShow', 'audio.seasonColumn', 'audio.episodeColumn');
    }
    if (this.showExclusions) columns.push('tvCompleteness.exclusions');
    const keys = ['version', 'compliant', 'issues', 'undetermined', 'missingNames', 'noKnownLanguage',
      'notMultilingual', 'needsLanguages', 'metadataUnavailable', 'unspecifiedLanguage', 'untitled', 'unnamedCollection',
      'season', 'specials', 'unknownSeason', 'unknownShow'];
    const labels = Object.fromEntries(keys.map(k => [k, this.i18n.translate('audio.' + k, {
      number: '#', names: '#', count: '#',
    })]));
    const languages = Object.fromEntries(this.resultLanguages.map(l => [l.code, this.languageName(l.code)]));
    this.api.downloadResults(this.server.source, this.id, {
      ...this.query(), format, language: this.i18n.language, labels, languages,
      columns: columns.map(k => this.i18n.translate(k)),
    }).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: file => {
        const link = document.createElement('a');
        link.download = `gaps-audio-${new Date().toISOString().slice(0, 10)}.${format}`;
        link.href = URL.createObjectURL(file);
        try {
          link.click();
        } finally {
          setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        }
      },
      error: () => { this.error = 'audio.exportFailed'; },
    });
  }

  exclusionEntries: AudioExclusion[] = [];
  exclusionPage = 1;
  exclusionQuery = '';
  languageSearch = '';
  languageMatches: AudioLanguage[] = [];
  languageSearchStatus = '';
  get openGroups() { return this.view.open; }
  get openSeasons() { return this.view.seasons; }
  readonly openExclusionDetails = new Set<string>();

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
      filters.unknown, filters.inconsistent]
      .filter(Boolean).length;
  }

  get hasFilters(): boolean {
    return !!(this.advancedFilterCount || this.filters.query || this.filters.view !== DEFAULT_AUDIO_FILTERS.view);
  }

  get pageCount(): number {
    return Math.max(1, Math.ceil(this.totalGroups / this.pageSize));
  }

  get firstEntry(): number {
    return (this.page - 1) * this.pageSize + 1;
  }

  get lastEntry(): number {
    return Math.min(this.page * this.pageSize, this.totalGroups);
  }

  get pageGroups(): AudioGroup[] {
    // Never render old show headers as episodes while the new page is loading.
    if (this.snapshotId) return this.replacingGroups ? [] : this.results.groups;
    return this.display === 'cards'
      ? this.results.groups.slice(0, this.view.cardLimit)
      : this.results.groups.slice(this.firstEntry - 1, this.lastEntry);
  }

  get hasMoreCards(): boolean {
    return (!this.inFlight || this.nextPage.state === 'loading') && this.view.cardLimit < this.totalGroups;
  }

  loadMoreCards(): void {
    if (this.snapshotId) return this.loadPage(true);
    this.view.cardLimit += CARD_BATCH_SIZE;
  }

  select(id: string): void {
    this.endSnapshotRefresh();
    this.cancelPage();
    this.pageFailed = false;
    this.cleanup = undefined;
    this.snapshotId = undefined;
    this.scopes = {};
    this.statusRequest?.unsubscribe();
    this.polling?.unsubscribe();
    this.id = id;
    this.editing = !id;
    this.showFilters = false;
    this.error = '';
    this.result = null;
    this.progress = null;
    this.lastRun = null;
    this.pendingCollection = null;
    this.scanView.page = 1;
    this.scanView.cardLimit = CARD_BATCH_SIZE;
    this.scanView.collapsed.clear();
    this.scanView.complete.clear();
    this.excludedView = this.newView();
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
    this.scanView.filters = id ? { ...DEFAULT_AUDIO_FILTERS, ...this.readStorage<AudioFilters>(this.filterKey()) }
      : { ...DEFAULT_AUDIO_FILTERS };
    const layout = id ? this.readStorage<{ display: AudioDisplay; sort: AudioSort; direction: SortDirection }>(this.layoutKey()) : null;
    this.display = layout?.display === 'cards' ? 'cards' : 'table';
    this.scanView.sort = layout?.sort === 'library' || layout?.sort === 'year' || layout?.sort === 'issues' ? layout.sort : 'title';
    this.scanView.direction = layout?.direction === 'desc' ? 'desc' : 'asc';
    this.lastGrouping = this.scanView.filters.grouped;
    this.excludedView.filters.grouped = this.lastGrouping;
    this.rebuild();
    this.loading = !!id;
    this.firstPagePending = !!id;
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

  protected currentLibraryNumber(scan: AudioProgress): number {
    // At the last batch, processed includes the library still displayed.
    const index = this.selectedProfile?.libraries.indexOf(scan.library) ?? -1;
    return index >= 0 ? index + 1 : Math.min(scan.total, scan.processed + 1);
  }

  refreshResults(): void {
    if (!this.server || !this.id || this.progress || this.loading || this.busy || this.inFlight) return;
    this.error = '';
    this.beginSnapshotRefresh();
    this.fetchStatus(this.id);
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
        if (this.id !== profile.id) return;
        this.busy = false;
        this.editing = false;
        this.statusRequest?.unsubscribe();
        this.cancelPage();
        this.clearScanResults();
        this.progress = { trigger: 'manual', processed: 0, total: profile.libraries.length, library: '', itemsProcessed: 0,
          libraryItemsProcessed: 0, libraryItemsTotal: null, cancelling: false, phase: 'library' };
        this.watchProgress(profile.id, true);
      },
      error: error => this.report(error),
    });
  }

  cancelScan(): void {
    if (!this.server || !this.progress || this.progress.cancelling || this.busy) return;
    this.busy = true;
    this.api.cancel(this.server.source, this.id).pipe(timeout(15000), takeUntilDestroyed(this.destroyRef)).subscribe({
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

  setExclusion(key: string, excluded: boolean, title = ''): void {
    if (this.snapshotId) {
      this.lookupScope(key, libraries => this.confirmItem(key, excluded, title, libraries,
        this.result?.settings.kind === 'tv' ? 'audioShows' : 'audioMovies'));
      return;
    }
    const kind = this.result?.settings.kind ?? this.selectedProfile?.kind ?? 'movie';
    const view = kind === 'tv' ? 'audioShows' : 'audioMovies';
    const [rule] = audioExclusions(this.result, { [key]: title }, kind);
    this.confirmItem(key, excluded, title, rule.libraries, view);
  }

  private confirmItem(key: string, excluded: boolean, title: string, libraries: string[],
                      view: 'audioShows' | 'audioMovies'): void {
    if (libraries.length > 1 || confirmationMode(view) !== 'off') {
      const item = key.startsWith('item/') ? this.result?.rows.find(row => itemKey(row) === key)
        ?? this.pageGroups.flatMap(g => [...g.rows, ...g.seasons.flatMap(s => s.rows)])
          .find(row => itemKey(row) === key) : undefined;
      const target = item?.seriesTitle
        ? [item.seriesTitle, this.episodeNumber(item), item.title].filter(Boolean).join(' · ')
        : title || key;
      const name = [this.selectedProfile?.name, target].filter(Boolean).join(' · ');
      let message = this.i18n.translate(excluded ? 'confirmations.exclude' : 'recommended.confirmRestoreTitle', { name });
      if (libraries.length > 1) {
        message += ' ' + this.i18n.translate('confirmations.sharedLibraries', { libraries: libraries.join(', ') });
      }
      this.pendingCollection = { key, exclude: excluded, message };
      return;
    }
    this.applyExclusion(key, excluded);
  }

  private applyExclusion(key: string, excluded: boolean): void {
    if (!this.server || this.busy) return;
    const id = this.id;
    if (this.snapshotId) this.beginSnapshotRefresh();
    else this.busy = true;
    this.error = '';
    const update = this.snapshotId
      ? this.api.exclude(this.server.source, id, key, excluded, this.snapshotId)
      : this.api.exclude(this.server.source, id, key, excluded);
    update.pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: exclusions => {
        if (this.id !== id) return;
        if (this.snapshotId) return this.fetchStatus(id);
        this.busy = false;
        this.exclusions = exclusions;
        this.refreshExclusions();
        this.rebuild();
      },
      error: error => {
        if (this.id !== id) return;
        if (!this.snapshotId) return this.report(error);
        const key = error.error?.errorKey || 'audio.error.request';
        this.fetchStatus(id, false, key === 'audio.error.exclusionMissing' ? '' : key);
      },
    });
  }

  changeFilters(typing = false): void {
    if (!this.showExclusions) {
      this.writeStorage(this.filterKey(), this.filters);
      if (this.scanView.filters.grouped !== this.lastGrouping) {
        this.lastGrouping = this.filters.grouped;
        this.excludedView.filters.grouped = this.filters.grouped;
        this.excludedView.page = 1;
        this.excludedView.cardLimit = CARD_BATCH_SIZE;
      }
    }
    this.view.page = 1;
    this.view.cardLimit = CARD_BATCH_SIZE;
    this.completeCollections.clear();
    this.rebuild(typing);
  }

  clearLanguageCount(input: HTMLInputElement): void {
    this.filters.languageCount = null;
    this.changeFilters();
    input.focus();
  }

  setDisplay(display: AudioDisplay): void {
    this.display = display;
    if (this.snapshotId) this.loadPage();
    this.saveLayout();
  }

  setSort(sort: AudioSort): void {
    this.view.sort = sort;
    this.view.direction = sort === 'issues' ? 'desc' : 'asc';
    this.applySort();
  }

  toggleSortDirection(): void {
    this.view.direction = this.sortDirection === 'asc' ? 'desc' : 'asc';
    this.applySort();
  }

  private applySort(): void {
    if (!this.snapshotId) sortAudioGroups(this.results.groups, this.sort, this.sortDirection);
    this.view.page = 1;
    this.view.cardLimit = CARD_BATCH_SIZE;
    this.completeCollections.clear();
    if (this.snapshotId) this.loadPage();
    this.saveLayout();
  }

  private saveLayout(): void {
    if (this.id) this.writeStorage(this.layoutKey(), { display: this.display, sort: this.scanView.sort, direction: this.scanView.direction });
  }

  async exportResults(format: ExportFormat): Promise<void> {
    if (this.refreshingSnapshot) return;
    const scanned = this.result;
    if (!scanned || !this.results.count) return;
    if (this.snapshotId) return this.downloadResults(format);
    const items = new Map<string, AudioItem>();
    for (const group of this.results.groups) {
      for (const item of group.rows) items.set(audioItemIdentity(item), item);
    }
    const rows = [...items.values()].map(item => {
      const row = this.exportRow(item, scanned.settings.kind);
      if (this.showExclusions) row[this.i18n.translate('tvCompleteness.exclusions')] =
        this.rulesFor(item).map(rule => this.exclusionLabel(rule)).join(' | ');
      return row;
    });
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

  sortColumn(key: AudioSort): void {
    if (this.sort === key) this.toggleSortDirection();
    else this.setSort(key);
  }

  goToPage(page: number, anchor?: HTMLElement): void {
    this.view.page = Math.min(Math.max(page, 1), this.pageCount);
    this.completeCollections.clear();
    if (this.snapshotId) this.loadPage();
    anchor?.scrollIntoView({ block: 'start' });
  }

  posterFailed(image: HTMLImageElement, fallback?: string | null): void {
    if (fallback && image.getAttribute('src') !== fallback) {
      image.src = fallback;
    } else {
      image.hidden = true;
    }
  }

  toggleGroup(key: string): void {
    this.completeCollections.delete(key);
    this.toggle(this.openGroups, key);
  }

  collectionItems(group: AudioGroup): AudioItem[] {
    return this.completeCollections.has(group.key) ? group.collectionRows : group.rows;
  }

  resetFilters(): void {
    this.view.filters = { ...DEFAULT_AUDIO_FILTERS, grouped: this.filters.grouped };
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
    if (group.title && group.exclusion.startsWith('collection/')) return collectionName(group.title);
    return group.title || this.i18n.translate(group.exclusion.startsWith('collection/')
      ? 'audio.unnamedCollection' : 'audio.unknownShow');
  }

  seasonName(number: number | null): string {
    return this.i18n.translate(number === null ? 'audio.unknownSeason' : number === 0 ? 'audio.specials' : 'audio.season',
      { number: number ?? '' });
  }

  exclusionLabel({ key, label, scope, rows }: AudioExclusion): string {
    if (scope === 'collection' && label) return collectionName(label);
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

  private fetchStatus(id: string, restoreDraft = false, editError = ''): void {
    if (!this.server) return;
    this.statusRequest?.unsubscribe();
    this.statusRequest = this.api.status(this.server.source, id).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: state => {
        if (this.id !== id) return;
        this.endSnapshotRefresh();
        this.receive(state);
        if (editError) this.error = editError;
        if (restoreDraft) this.draft = this.newSettings(state.profile);
        this.watchProgress(id, !!state.progress);
      },
      error: error => {
        if (this.id !== id) return;
        const refresh = this.refreshingSnapshot;
        this.endSnapshotRefresh();
        this.report(error);
        if (refresh) this.watchProgress(id, false);
      },
    });
  }

  private clearScanResults(): void {
    this.snapshotId = undefined;
    this.pendingCollection = null;
    this.result = null;
    for (const view of [this.scanView, this.excludedView]) {
      view.total = 0;
      view.results = this.emptyResults();
      view.complete.clear();
    }
    this.firstPagePending = true;
  }

  private receive(state: AudioStatus): void {
    this.cancelPage();
    if (this.snapshotId !== state.snapshotId) {
      this.pendingCollection = null;
      this.scanView.total = this.excludedView.total = 0;
      this.scanView.results = this.emptyResults();
      this.excludedView.results = this.emptyResults();
    }
    this.snapshotId = state.snapshotId;
    this.progress = state.progress;
    this.lastRun = state.lastRun ?? state.profile.lastRun ?? null;
    this.error = state.errorKey || (state.error ? 'audio.error.read' : '');
    this.exclusions = state.profile.exclusions;
    if (this.result?.completedAt !== state.result?.completedAt) {
      this.scanView.complete.clear();
      this.excludedView.complete.clear();
    }
    this.result = state.result;
    this.loading = false;
    this.profiles = this.profiles.map(profile => profile.id === state.profile.id ? state.profile : profile);
    if (this.manualScan) return this.clearScanResults();
    for (const language of state.languageLabels ?? []) this.discoveredLanguages.set(language.code, language);
    const codes = new Set(state.result?.rows.flatMap(item => item.languages) ?? []);
    if (state.result) {
      for (const language of state.result.settings.required) codes.add(language);
      if (state.result.settings.preferred) codes.add(state.result.settings.preferred);
    }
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
        const wasManual = this.manualScan;
        this.progress = state.progress;
        if (wasManual && !this.manualScan) this.loading = true;
        if (wasManual !== this.manualScan || !!state.progress !== active || state.lastRun?.completedAt !== this.lastRun?.completedAt) {
          this.polling?.unsubscribe();
          this.fetchStatus(id);
        }
      },
      error: error => this.report(error),
    });
  }

  private rebuild(typing = false): void {
    if (this.snapshotId) return this.loadPage(false, typing);
    const scan = this.scanView;
    scan.results = this.result ? audioResults(this.result, scan.filters, this.exclusions, scan.sort, scan.direction) : this.emptyResults();
    scan.page = Math.min(scan.page, Math.max(1, Math.ceil(scan.results.groups.length / this.pageSize)));
    if (this.result) {
      const view = this.excludedView;
      const { results, rules } = excludedAudio(this.result, this.exclusionEntries, view.filters, view.sort, view.direction);
      view.results = results;
      view.page = Math.min(view.page, Math.max(1, Math.ceil(results.groups.length / this.pageSize)));
      this.itemRules = rules;
    }
  }

  private refreshExclusions(): void {
    this.exclusionEntries = audioExclusions(this.result, this.exclusions, this.result?.settings.kind ?? this.draft.kind);
    this.exclusionPage = Math.min(this.exclusionPage, Math.max(1, Math.ceil(this.matchingExclusions.length / this.pageSize)));
  }

  private emptyResults(): ReturnType<typeof audioResults> {
    return { groups: [], count: 0, issues: 0, undetermined: 0, collections: 0 };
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

