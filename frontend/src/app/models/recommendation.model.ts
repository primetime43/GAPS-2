export interface CollectionGap {
  tvdbId?: number;
  imdbId?: string;
  tmdbId: number;
  name: string;
  year: string;
  releaseDate?: string;
  posterUrl: string | null;
  overview: string;
  collectionName: string;
  libraries?: string[];
  owned: boolean;
  voteAverage?: number;
  voteCount?: number;
  genreIds?: number[];
  popularity?: number;
}

/**
 * Normalized gap used by the unified Missing view for both movies (TMDB
 * collections) and TV shows (TheTVDB franchises).
 */
export interface Gap {
  id: number;            // TMDB ID for Similar; otherwise TMDB movies / TVDB shows
  name: string;
  year: string | number;
  releaseDate?: string;  // movies only; used for "hide future releases"
  posterUrl: string | null;
  overview: string;
  groupName: string;     // collection name (movies) or franchise name (TV)
  libraries?: string[];  // scanned movie libraries that discovered this collection
  owned: boolean;
  externalUrl: string;   // TMDB or TheTVDB page for the title
  radarrEligible: boolean; // movies → Radarr
  sonarrEligible: boolean; // shows → Sonarr
  imdbRating?: number;     // IMDb aggregate rating (movies, when enabled)
  imdbVotes?: number;      // IMDb vote count
  tmdbRating?: number;     // TMDB vote average (movies)
  tmdbVotes?: number;      // TMDB vote count (movies)
  genreIds?: number[];     // TMDB genre ids (movies) — used by the genre filter
  popularity?: number;     // TMDB popularity metadata
  tmdbId?: number;         // TMDB id (TV gaps key on tvdbId, so id alone isn't it)
  tvdbId?: number;         // Explicit TV ID; actor credits may only have a TMDB ID
  imdbId?: string;         // IMDb id, when known (TV) — for building IMDb links
}
