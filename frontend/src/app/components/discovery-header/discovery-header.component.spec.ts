import { ComponentFixture, TestBed } from '@angular/core/testing';
import { DiscoveryHeaderComponent } from './discovery-header.component';
import { I18nService } from '../../services/i18n.service';

describe('DiscoveryHeaderComponent', () => {
  let fixture: ComponentFixture<DiscoveryHeaderComponent<string, string>>;

  beforeEach(async () => {
    await TestBed.configureTestingModule({ imports: [DiscoveryHeaderComponent] }).compileComponents();
    fixture = TestBed.createComponent(DiscoveryHeaderComponent);
    fixture.componentRef.setInput('idPrefix', 'test');
    fixture.componentRef.setInput('title', 'Test results');
    fixture.componentRef.setInput('sortBy', 'year');
    fixture.componentRef.setInput('linkProvider', 'tmdb');
    fixture.detectChanges();
    await fixture.whenStable();
  });

  it('keeps search, sorting, and filters available with zero results', () => {
    expect(fixture.nativeElement.querySelector('.result-controls input')).toBeTruthy();
    expect(fixture.nativeElement.querySelector('.result-sort').value).toBe('year');
    expect(fixture.nativeElement.querySelector('#testMinRating')).toBeTruthy();
    expect(fixture.nativeElement.textContent).toContain('All');
    expect(fixture.nativeElement.textContent).toContain('(0)');
    const change = spyOn(fixture.componentInstance.viewChange, 'emit');
    fixture.nativeElement.querySelectorAll('[aria-label="Owned or missing"] button')[2].click();
    expect(change).toHaveBeenCalledWith('missing');
  });

  it('orders the displayed sort labels in the current language and preserves selection', async () => {
    const i18n = TestBed.inject(I18nService);
    const sort: HTMLSelectElement = fixture.nativeElement.querySelector('.result-sort');
    const labels = () => Array.from(sort.options, option => option.text);
    expect(labels()).toEqual(['Default', 'Rating (TMDB)', 'Title', 'Vote count (TMDB)', 'Year']);
    expect(sort.value).toBe('year');

    try {
      i18n.use('fr');
      fixture.detectChanges();
      await fixture.whenStable();
      expect(labels()).toEqual(['Année', 'Nombre de votes (TMDB)', 'Note (TMDB)', 'Par défaut', 'Titre']);
      expect(sort.value).toBe('year');
    } finally {
      i18n.use('en');
    }
  });

  it('renders result options as one framed control with an inset active pill', () => {
    fixture.componentRef.setInput('view', 'owned');
    fixture.detectChanges();
    const group = fixture.nativeElement.querySelector('[aria-label="Owned or missing"]');
    const buttons = group.querySelectorAll('.btn');
    expect(group.classList).toContain('segmented-control');
    expect(getComputedStyle(group).padding).toBe('2px');
    expect(getComputedStyle(group).borderRadius).toBe('8px');
    expect(getComputedStyle(buttons[1]).marginLeft).toBe('0px');
    expect(getComputedStyle(buttons[1]).borderWidth).toBe('0px');
    expect(getComputedStyle(buttons[1]).borderRadius).toBe('6px');
  });

  it('shares the introduction, media switch, and library selection without showing result controls', () => {
    fixture.componentRef.setInput('section', 'intro');
    fixture.componentRef.setInput('description', 'Choose your libraries.');
    fixture.componentRef.setInput('showMediaToggle', true);
    fixture.componentRef.setInput('libraries', [{ title: 'Movies', type: 'movie' }, { title: '4K', type: 'movie' }]);
    fixture.componentRef.setInput('selectedLibraries', ['Movies']);
    fixture.componentRef.setInput('requireLibrary', true);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('h3').textContent).toBe('Test results');
    expect(fixture.nativeElement.textContent).toContain('Choose your libraries.');
    expect(fixture.nativeElement.querySelector('.result-controls')).toBeNull();
    expect(fixture.nativeElement.querySelector('#test-lib-Movies').disabled).toBeTrue();
    const library = spyOn(fixture.componentInstance.libraryToggle, 'emit');
    fixture.nativeElement.querySelector('#test-lib-4K').click();
    expect(library).toHaveBeenCalledWith('4K');
    expect(fixture.componentInstance.selectedLibraries).toEqual(['Movies']);
    const media = spyOn(fixture.componentInstance.mediaTypeChange, 'emit');
    fixture.nativeElement.querySelectorAll('[aria-label="Media type"] button')[1].click();
    expect(media).toHaveBeenCalledWith('tv');
  });

  it('shows the empty-library message and keeps busy library selectors disabled', () => {
    fixture.componentRef.setInput('section', 'intro');
    fixture.componentRef.setInput('serverName', 'Test server');
    fixture.componentRef.setInput('mediaType', 'tv');
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('No TV libraries found on');
    expect(fixture.nativeElement.textContent).toContain('Test server');
    fixture.componentRef.setInput('libraries', [{ title: 'TV', type: 'show' }]);
    fixture.componentRef.setInput('librariesDisabled', true);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('fieldset').disabled).toBeTrue();
  });

  it('keeps Back available while loading and hides controls until results arrive', () => {
    fixture.componentRef.setInput('loading', true);
    fixture.componentRef.setInput('loadingMessage', 'Finding titles...');
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.result-controls')).toBeNull();
    expect(fixture.nativeElement.textContent).toContain('Finding titles...');
    const back = spyOn(fixture.componentInstance.back, 'emit');
    fixture.nativeElement.querySelector('.result-toolbar button').click();
    expect(back).toHaveBeenCalled();
  });

  it('flips the arrow and describes the direction for the selected sort', () => {
    const direction: HTMLButtonElement = fixture.nativeElement.querySelector('button.result-direction');
    expect(direction.textContent?.trim()).toBe('↓');
    expect(direction.getAttribute('aria-label')).toContain('Switch to Ascending (oldest first)');
    const changed = spyOn(fixture.componentInstance.sortDirectionChange, 'emit');
    direction.click();
    expect(changed).toHaveBeenCalledWith('asc');

    fixture.componentRef.setInput('sortBy', 'name');
    fixture.detectChanges();
    expect(direction.textContent?.trim()).toBe('↑');
    expect(direction.getAttribute('aria-label')).toContain('Switch to Descending (Z–A)');
    direction.click();
    expect(changed).toHaveBeenCalledWith('desc');

    for (const sort of ['default', 'relevance']) {
      fixture.componentRef.setInput('sortBy', sort);
      fixture.detectChanges();
      expect(fixture.nativeElement.querySelector('.result-direction')).toBeNull();
    }
  });

  it('normalizes cleared and out-of-range rating limits from the inputs', () => {
    const rating = spyOn(fixture.componentInstance.minRatingChange, 'emit');
    const votes = spyOn(fixture.componentInstance.minVoteCountChange, 'emit');
    const input = fixture.nativeElement.querySelector('#testMinRating');
    input.value = '12';
    input.dispatchEvent(new Event('input'));
    expect(rating).toHaveBeenCalledWith(10);
    input.value = '';
    input.dispatchEvent(new Event('input'));
    expect(rating).toHaveBeenCalledWith(0);
    const voteInput = fixture.nativeElement.querySelector('#testMinVotes');
    voteInput.value = '110.5';
    voteInput.dispatchEvent(new Event('input'));
    expect(votes).toHaveBeenCalledWith(110);
  });

  it('labels sources explicitly and separates the source selector from badge toggles', async () => {
    fixture.componentRef.setInput('ratingSource', 'imdb');
    fixture.componentRef.setInput('sortBy', 'votes');
    fixture.detectChanges();
    await fixture.whenStable();
    const text = fixture.nativeElement.textContent;
    expect(text).toContain('Rating (IMDb)');
    expect(text).toContain('Vote count (IMDb)');
    expect(text.toLowerCase()).not.toContain('popularity');
    expect(text).toContain('Minimum IMDb rating');
    expect(text).toContain('Minimum IMDb votes');
    expect(text).toContain('display only');
    const source = spyOn(fixture.componentInstance.ratingSourceChange, 'emit');
    const select = fixture.nativeElement.querySelector('#testRatingSource');
    select.value = 'tmdb';
    select.dispatchEvent(new Event('change'));
    expect(source).toHaveBeenCalledWith('tmdb');
    expect(fixture.componentInstance.showImdbRatings).toBeFalse();

    fixture.componentRef.setInput('ratingSource', 'tmdb');
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Rating (TMDB)');
    expect(fixture.nativeElement.textContent).toContain('Vote count (TMDB)');
    expect(fixture.nativeElement.textContent).not.toContain('Rating (IMDb)');
  });
  it('enforces TV provider visibility centrally and restores movie options on switching back', async () => {
    fixture.componentRef.setInput('mediaType', 'tv');
    fixture.componentRef.setInput('linkProvider', 'imdb');
    fixture.componentRef.setInput('sortOptions', [
      { value: 'relevance', label: 'TMDB relevance' },
      { value: 'rating', label: 'Rating' }, { value: 'votes', label: 'Vote count' },
    ]);
    fixture.detectChanges();
    await fixture.whenStable();
    expect(fixture.nativeElement.textContent).not.toContain('TMDB');
    expect(fixture.nativeElement.querySelector('#testShowTmdb')).toBeNull();
    expect(fixture.nativeElement.querySelector('#testRatingSource').value).toBe('imdb');
    expect(fixture.nativeElement.querySelector('#testLinkProvider option[value="tmdb"]')).toBeNull();
    expect(fixture.nativeElement.textContent).toContain('Minimum IMDb rating');
    fixture.componentRef.setInput('mediaType', 'movie');
    fixture.detectChanges();
    await fixture.whenStable();
    expect(fixture.nativeElement.querySelector('#testShowTmdb')).not.toBeNull();
    expect(fixture.nativeElement.querySelector('#testLinkProvider option[value="tmdb"]')).not.toBeNull();
    expect(fixture.nativeElement.textContent).toContain('TMDB relevance');
    expect(fixture.nativeElement.querySelector('#testRatingSource').value).toBe('tmdb');
  });

});
