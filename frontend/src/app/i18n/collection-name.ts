/** Strip provider labels for display only. Keep the original grouping and exclusion keys. */
export function collectionName(name: string): string {
  return name.replace(/^(?:collection|franchise)\s*[:·–—-]\s*/i, '')
    .replace(/\s+(?:[·–—-]\s*)?(?:collection|franchise)$/i, '').trim() || name;
}
