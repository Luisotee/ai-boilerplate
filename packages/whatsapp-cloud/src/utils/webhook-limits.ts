/**
 * Bounds concurrent Cloud webhook processing.
 *
 * `POST /webhook` returns 200 immediately and hands the payload to a
 * fire-and-forget task, so without a bound one authorized sender can have any
 * number of downloads, transcriptions and AI polls in flight. A slot is
 * reserved *before* the 200 is sent: when none is free the route answers 503,
 * which Meta retries, so a refused batch is delayed instead of being dropped
 * silently after an acknowledged 200.
 */
import { logger } from '../logger.js';

const MAX_CONCURRENT_BATCHES = 8;

let activeBatches = 0;

/** Reserve a processing slot; false when saturated (the caller refuses the batch). */
export function reserveWebhookSlot(): boolean {
  if (activeBatches >= MAX_CONCURRENT_BATCHES) {
    logger.warn({ active: activeBatches }, 'Webhook processing is saturated; refusing the batch');
    return false;
  }
  activeBatches++;
  return true;
}

/** Hand a reserved slot back once the batch settles. */
export function releaseWebhookSlot(): void {
  if (activeBatches > 0) activeBatches--;
  else logger.warn('Webhook slot released without a reservation');
}
