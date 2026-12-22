import { CommonModule } from '@angular/common';
import { Component, EventEmitter, Input, Output, inject } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { RouterModule } from '@angular/router';
import { ImdbRatingsLoader } from '../../services/imdb-ratings-loader';
import { MediaLibrary } from '../../models/media-server.model';
import { GapSortKey, RatingSource, SortDirection } from '../../services/gap-view.service';
import { I18nService } from '../../services/i18n.service';
import { TranslatePipe } from '../../pipes/translate.pipe';

export const DISCOVERY_SORT_OPTIONS: ReadonlyArray<{ value: GapSortKey; label: string }> = [
  { value: 'default', label: 'Default' },
  { value: 'rating', label: 'Rating' },
  { value: 'votes', label: 'Vote count' },
  { value: 'year', label: 'Year' },
  { value: 'name', label: 'Title' },
];

/** Shared introduction/library picker and results toolbar for discovery views.
 * Views retain their data loading, filtering, and saved preferences. */
@Component({
  selector: 'app-discovery-header',
  standalone: true,
  imports: [CommonModule, FormsModule, RouterModule, TranslatePipe],
  templateUrl: './discovery-header.component.html',
  styleUrls: ['./discovery-header.component.scss'],
})
export class DiscoveryHeaderComponent<Sort extends string, Link extends string> {
  private readonly i18n = inject(I18nService);
  readonly views = ['all', 'owned', 'missing'] as const;
  @Input({ required: true }) idPrefix = '';
  @Input() section: 'intro' | 'results' = 'results';
  @Input() description = '';
  @Input() mediaType: 'movie' | 'tv' = 'movie';
  @Input() showMediaToggle = false;
  @Input() mediaDisabled = false;
  @Input() libraries: MediaLibrary[] = [];
  @Input() selectedLibraries: string[] = [];
  @Input() serverName = '';
  @Input() showLibraries = true;
  @Input() librariesDisabled = false;
  @Input() requireLibrary = false;
  @Input() libraryLabel = 'discovery.libraryLabel';
  @Input() title = '';
  @Input() backLabel = 'discovery.back';
  @Input() loading = false;
  @Input() loadingMessage = '';
  @Input() view: 'all' | 'owned' | 'missing' = 'all';
  @Input() exclusionCount: number | null = null;
  @Input() showingExclusions = false;
  @Input() allCount = 0;
  @Input() ownedCount = 0;
  @Input() missingCount = 0;
  @Input() search = '';
  @Input() searchPlaceholder = 'discovery.filterByTitle';
  @Input() sortBy: Sort;
  @Input() groupSortLabel: string | null = null;
  @Input() sortDirection?: SortDirection;
  @Input() sortOptions: ReadonlyArray<{ value: string; label: string }> = DISCOVERY_SORT_OPTIONS;
  @Input() showImdbRatings = false;
  @Input() showTmdbRatings = true;
  @Input() allowTmdbRatings = true;
  @Input() showRatingLimits = true;
  @Input() minRating = 0;
  @Input() minVoteCount = 0;
  @Input() ratingSource: RatingSource = 'tmdb';
  @Input() allowTmdbSource = true;
  @Input() ratingsAvailable = true;
  @Input() hasExtraFilters = false;
  @Input() inlineFilterCount: number | null = null;
  @Output() resetFilters = new EventEmitter<void>();
  filtersOpen = false;
  @Input() ratingHelp = 'discovery.minimumHelp';
  @Input() linkProvider: Link;
  @Input() linkOptions: ReadonlyArray<{ value: string; label: string }> = [
    { value: 'tmdb', label: 'TMDB' }, { value: 'imdb', label: 'IMDb' },
  ];
  @Input() showLinkProvider = true;
  @Input() imdbState: ImdbRatingsLoader | null = null;

  @Output() back = new EventEmitter<void>();
  @Output() mediaTypeChange = new EventEmitter<'movie' | 'tv'>();
  @Output() libraryToggle = new EventEmitter<string>();
  @Output() viewChange = new EventEmitter<'all' | 'owned' | 'missing'>();
  @Output() exclusionsSelected = new EventEmitter<void>();
  @Output() searchChange = new EventEmitter<string>();
  @Output() sortByChange = new EventEmitter<Sort>();
  @Output() sortDirectionChange = new EventEmitter<SortDirection>();
  @Output() showImdbRatingsChange = new EventEmitter<boolean>();
  @Output() showTmdbRatingsChange = new EventEmitter<boolean>();
  @Output() minRatingChange = new EventEmitter<number>();
  @Output() minVoteCountChange = new EventEmitter<number>();
  @Output() ratingSourceChange = new EventEmitter<RatingSource>();
  @Output() linkProviderChange = new EventEmitter<Link>();
  @Output() retryImdb = new EventEmitter<void>();

  get effectiveRatingSource(): RatingSource { return this.mediaType === 'tv' ? 'imdb' : this.ratingSource; }
  get ratingSourceLabel(): string { return this.effectiveRatingSource === 'imdb' ? 'IMDb' : 'TMDB'; }
  get visibleLinkOptions() {
    return this.mediaType === 'tv' ? this.linkOptions.filter(option => option.value !== 'tmdb') : this.linkOptions;
  }


  get sortingGroups(): boolean {
    return !!this.groupSortLabel && this.sortBy === 'default';
  }

  get effectiveSortDirection(): SortDirection {
    return this.sortDirection ?? (this.sortBy === 'name' || this.sortingGroups ? 'asc' : 'desc');
  }

  get reversedSortDirection(): SortDirection {
    return this.effectiveSortDirection === 'asc' ? 'desc' : 'asc';
  }

  directionLabel(direction: SortDirection): string {
    const ascending = direction === 'asc';
    if (this.sortBy === 'name' || this.sortingGroups) return ascending ? 'discovery.sort.az' : 'discovery.sort.za';
    if (this.sortBy === 'year') return ascending ? 'discovery.sort.oldest' : 'discovery.sort.newest';
    if (this.sortBy === 'missingCount') return ascending ? 'discovery.sort.fewestMissing' : 'discovery.sort.mostMissing';
    return ascending ? 'discovery.sort.lowHigh' : 'discovery.sort.highLow';
  }

  get alphabeticalSortOptions(): ReadonlyArray<{ value: string; label: string }> {
    const language = this.i18n.language;
    return this.sortOptions
      .map(option => ({ value: option.value, label: this.i18n.translate(this.sortLabel(option)) }))
      .sort((a, b) => a.label.localeCompare(b.label, language));
  }

  private sortLabel(option: { value: string; label: string }): string {
    if (this.groupSortLabel && option.value === 'default') return this.groupSortLabel;
    if (this.mediaType === 'tv' && option.value === 'relevance') return 'discovery.sort.relevance';
    if (this.ratingsAvailable && option.value === 'rating') {
      return this.effectiveRatingSource === 'imdb' ? 'discovery.sort.ratingImdb' : 'discovery.sort.ratingTmdb';
    }
    if (this.ratingsAvailable && option.value === 'votes') {
      return this.effectiveRatingSource === 'imdb' ? 'discovery.sort.votesImdb' : 'discovery.sort.votesTmdb';
    }
    const keys: Record<string, string> = {
      default: 'discovery.sort.default', year: 'discovery.sort.year', name: 'discovery.sort.title',
      rating: 'discovery.sort.rating', votes: 'discovery.sort.votes',
    };
    return keys[option.value] || option.label;
  }

  sortAvailable(value: string): boolean {
    return !((value === 'rating' || value === 'votes') && !this.ratingsAvailable);
  }

  changeMinRating(value: number | null): void {
    this.minRatingChange.emit(Math.min(10, Math.max(0, Number(value) || 0)));
  }

  changeMinVotes(value: number | null): void {
    this.minVoteCountChange.emit(Math.max(0, Math.floor(Number(value) || 0)));
  }
}
