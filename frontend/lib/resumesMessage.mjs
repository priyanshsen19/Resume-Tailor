/**
 * Text for the "Recent resumes" panel, or null when the list speaks for itself.
 * A list that could not be loaded must never look like an empty or current one.
 */
export function resumesMessage({ count, loading, error, backend }) {
  if (loading) return count ? null : 'Loading…';
  if (error) return count ? `This list may be out of date. ${error}` : error;
  if (count) return null;
  if (backend === 'offline') return 'The server is not responding, so your resumes could not be loaded.';
  if (backend !== 'online') return 'Waiting for the server…';
  return 'Nothing yet. Resumes you tailor show up here for 24 hours.';
}
