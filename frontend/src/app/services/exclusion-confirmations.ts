export const confirmationViews = ['movies', 'tmdb', 'tvdb', 'episodes', 'audioMovies', 'audioShows'] as const;
export type ConfirmationView = typeof confirmationViews[number];
export type ConfirmationMode = 'default' | 'always' | 'off';

const prefix = 'gaps-confirm-exclusions.';

export function confirmationMode(view: ConfirmationView): ConfirmationMode {
  try {
    const mode = localStorage.getItem(prefix + view);
    if (mode === 'always' || mode === 'off') return mode;
  } catch { /* Use the original behaviour when browser storage is unavailable. */ }
  return 'default';
}

export function saveConfirmationMode(view: ConfirmationView, mode: ConfirmationMode): void {
  if (mode === 'default') localStorage.removeItem(prefix + view);
  else localStorage.setItem(prefix + view, mode);
}
