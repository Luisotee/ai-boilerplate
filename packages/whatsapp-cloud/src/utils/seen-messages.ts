/**
 * Bounded memory of Cloud message ids already handled.
 *
 * Meta may redeliver a signed webhook (a lost 200, a retry) and anyone holding
 * a captured signed body can replay it. The AI API suppresses the duplicate
 * reply, but only after the client downloaded the media and paid for its
 * transcription; this drops the redelivery before that work.
 */
const TTL_MS = 30 * 60_000;
const MAX_ENTRIES = 5_000;

const seen = new Map<string, number>();

/** True the first time an id is seen within the window; false afterwards. */
export function isFirstDelivery(messageId: string): boolean {
  const now = Date.now();
  if (seen.size >= MAX_ENTRIES) {
    for (const [id, at] of seen) {
      if (now - at >= TTL_MS) seen.delete(id);
    }
    if (seen.size >= MAX_ENTRIES) {
      // Still full of live ids: drop the oldest batch, bounded work remains.
      let dropped = 0;
      for (const id of seen.keys()) {
        seen.delete(id);
        if (++dropped >= 500) break;
      }
    }
  }
  const at = seen.get(messageId);
  if (at !== undefined && now - at < TTL_MS) return false;
  seen.set(messageId, now);
  return true;
}
