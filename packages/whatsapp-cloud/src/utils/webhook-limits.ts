/**
 * Bounds concurrent Cloud webhook processing.
 *
 * `POST /webhook` returns 200 immediately and hands the payload to a
 * fire-and-forget task, so without a bound one authorized sender can have any
 * number of downloads, transcriptions and AI polls in flight. A slot is
 * reserved *before* the 200 is sent: when none is free the route answers 503,
 * which Meta retries, so a refused batch is delayed instead of being dropped
 * silently after an acknowledged 200.
 *
 * A single sender also has a cap of its own. A slot is held for the whole
 * batch, AI poll included (up to two minutes), so without it one busy phone
 * could take all eight slots and stall every other sender until its polls
 * finish.
 */
import { logger } from '../logger.js';

const MAX_CONCURRENT_BATCHES = 8;
const MAX_CONCURRENT_PER_SENDER = 2;

let activeBatches = 0;
const activeBySender = new Map<string, number>();

/**
 * Reserve a processing slot for `sender`; false when the global or that
 * sender's cap is reached (the caller refuses the batch).
 */
export function reserveWebhookSlot(sender: string): boolean {
  if (activeBatches >= MAX_CONCURRENT_BATCHES) {
    logger.warn({ active: activeBatches }, 'Webhook processing is saturated; refusing the batch');
    return false;
  }
  const mine = activeBySender.get(sender) ?? 0;
  if (mine >= MAX_CONCURRENT_PER_SENDER) {
    logger.warn(
      { active: mine, sender },
      'Sender over the concurrent webhook cap; refusing the batch'
    );
    return false;
  }
  activeBatches++;
  activeBySender.set(sender, mine + 1);
  return true;
}

/** Hand a reserved slot back once the batch settles. */
export function releaseWebhookSlot(sender: string): void {
  if (activeBatches > 0) activeBatches--;
  else logger.warn('Webhook slot released without a reservation');

  const mine = activeBySender.get(sender) ?? 0;
  if (mine > 1) activeBySender.set(sender, mine - 1);
  else activeBySender.delete(sender);
}
