import crypto from 'node:crypto';

/**
 * Constant-time check of an `X-API-Key` header against the configured key.
 *
 * Shared by the auth hook and the rate limiter's allowList: authenticated
 * inter-service calls all come from one IP (the AI API / worker), so a shared
 * per-IP budget would 429 — and lose — legitimate bot traffic during a burst.
 *
 * Compares byte lengths, not string lengths: a multi-byte header with the same
 * string length would otherwise make `timingSafeEqual` throw (→ HTTP 500).
 */
export function hasValidApiKey(header: string | string[] | undefined, expected: string): boolean {
  if (typeof header !== 'string' || header.length === 0) return false;
  const given = Buffer.from(header);
  const wanted = Buffer.from(expected);
  return given.length === wanted.length && crypto.timingSafeEqual(given, wanted);
}

/**
 * The key for `/metrics`: the `X-API-Key` header, or `Authorization: Bearer
 * <key>`, because a Prometheus scraper (Grafana Alloy) can send a bearer token
 * and not a custom header.
 */
export function hasValidMetricsKey(
  headers: { 'x-api-key'?: string | string[]; authorization?: string | string[] },
  expected: string
): boolean {
  if (hasValidApiKey(headers['x-api-key'], expected)) return true;
  const auth = headers.authorization;
  if (typeof auth !== 'string') return false;
  // Split on the first space only: `split(' ', 2)` would silently drop a
  // third segment and accept a malformed `Bearer <key> <junk>` header.
  const space = auth.indexOf(' ');
  if (space === -1) return false;
  const scheme = auth.slice(0, space);
  const token = auth.slice(space + 1);
  return scheme.toLowerCase() === 'bearer' && hasValidApiKey(token, expected);
}
