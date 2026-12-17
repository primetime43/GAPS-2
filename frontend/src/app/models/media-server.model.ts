export interface MediaLibrary {
  title: string;
  type: string;  // 'movie', 'show', 'artist', 'photo'
}

export interface ActiveServerResponse {
  server: string;
  hasToken?: boolean;
  server_url?: string;
  libraries: MediaLibrary[];
}
