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
 * There are two bounds. Every batch takes one global slot, and each distinct
 * sender in it also has a cap of its own: a slot is held for the whole batch,
 * AI poll included (up to two minutes), so without it one busy phone could take
 * all eight slots and stall every other sender until its polls finish.
 *
 * They are separate calls so a batch never becomes impossible to accept: a
 * payload carrying more senders than the global cap still takes a single global
 * slot (the cap counts batches, not senders), and a sender at its cap only
 * refuses the batch when *no* sender in it has room. A batch that carries one
 * busy sender next to others therefore still runs; that sender's own cap is
 * deliberately soft in this case, since only Meta can sign a multi-sender
 * payload.
 */
import { logger } from '../logger.js';

const MAX_CONCURRENT_BATCHES = 8;
const MAX_CONCURRENT_PER_SENDER = 2;

let activeBatches = 0;
const activeBySender = new Map<string, number>();

/** Reserve a batch's global slot; false when the global cap is reached. */
export function reserveWebhookBatchSlot(): boolean {
  if (activeBatches >= MAX_CONCURRENT_BATCHES) {
    logger.warn({ active: activeBatches }, 'Webhook processing is saturated; refusing the batch');
    return false;
  }
  activeBatches++;
  return true;
}

/** Hand a batch's global slot back once the batch settles. */
export function releaseWebhookBatchSlot(): void {
  if (activeBatches > 0) activeBatches--;
  else logger.warn('Webhook batch slot released without a reservation');
}

/** Reserve one of `sender`'s slots; false when that sender is at its cap. */
export function reserveSenderSlot(sender: string): boolean {
  const mine = activeBySender.get(sender) ?? 0;
  if (mine >= MAX_CONCURRENT_PER_SENDER) {
    logger.warn(
      { active: mine, sender },
      'Sender over the concurrent webhook cap; not reserving a slot for it'
    );
    return false;
  }
  activeBySender.set(sender, mine + 1);
  return true;
}

/** Hand one of `sender`'s slots back once its batch settles. */
export function releaseSenderSlot(sender: string): void {
  const mine = activeBySender.get(sender) ?? 0;
  if (mine > 1) activeBySender.set(sender, mine - 1);
  else activeBySender.delete(sender);
}
