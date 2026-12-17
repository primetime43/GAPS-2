import type { MediaLibrary } from './media-server.model';

export { MediaLibrary as PlexLibrary, ActiveServerResponse } from './media-server.model';

export interface PlexAuthResponse {
  oauth_url: string;
}

export interface PlexServersResponse {
  servers: string[];
  serverConnections?: { [name: string]: PlexConnection[] };
}

export interface PlexSaveRequest {
  server: string;
  libraries: MediaLibrary[];
  serverUrl?: string;
  token?: string;
}

export interface PlexConnection {
  url: string;
  local: boolean;
  label: string;
}
