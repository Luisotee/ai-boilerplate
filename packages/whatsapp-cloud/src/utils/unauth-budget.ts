/**
 * Fixed-window, per-key budgets for paths the rate limiter cannot cover.
 *
 * The auth hook answers 401 before the rate limiter runs, and the platform
 * webhook is exempt from API-key auth, so neither failed key attempts nor
 * webhook floods are counted by `@fastify/rate-limit`. The same helper caps how
 * many messages one webhook sender may push per minute. Entries are one-minute
 * windows, pruned as new ones arrive.
 */
interface Window {
  count: number;
  resetAt: number;
}

const WINDOW_MS = 60_000;
// Cap on tracked address/kind pairs, so spoofed sources cannot grow the map
// without bound. At the cap the oldest entries are dropped, still bounding work.
const MAX_TRACKED_KEYS = 10_000;
const PRUNE_BATCH = 1_000;

const windows = new Map<string, Window>();

/** Count one request; false means the caller's budget for this minute is spent. */
export function allowUnauthenticatedRequest(
  kind: string,
  ip: string,
  maxPerMinute: number
): boolean {
  const key = `${kind}:${ip}`;
  const now = Date.now();
  if (windows.size >= MAX_TRACKED_KEYS) {
    for (const [tracked, window] of windows) {
      if (now >= window.resetAt) windows.delete(tracked);
    }
    let pruned = 0;
    for (const tracked of windows.keys()) {
      windows.delete(tracked);
      if (++pruned >= PRUNE_BATCH) break;
    }
  }
  const current = windows.get(key);
  if (!current || now >= current.resetAt) {
    windows.set(key, { count: 1, resetAt: now + WINDOW_MS });
    return true;
  }
  current.count += 1;
  return current.count <= maxPerMinute;
}
