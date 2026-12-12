/**
 * Bounds concurrent Cloud webhook processing.
 *
 * `POST /webhook` returns 200 immediately and hands the payload to a
 * fire-and-forget task, so without a bound one authorized sender can have any
 * number of downloads, transcriptions and AI polls in flight. Slots cap the
 * concurrent batches; the per-sender one-minute budget caps how many of one
 * sender's messages are admitted at all.
 */
import { logger } from '../logger.js';

const MAX_CONCURRENT_BATCHES = 8;
const MAX_QUEUED_BATCHES = 32;

let activeBatches = 0;
const waiters: Array<() => void> = [];

/** Take a processing slot, or false when the queue is full (shed the batch). */
async function acquireSlot(): Promise<boolean> {
  if (activeBatches < MAX_CONCURRENT_BATCHES) {
    activeBatches++;
    return true;
  }
  if (waiters.length >= MAX_QUEUED_BATCHES) {
    return false;
  }
  await new Promise<void>((resolve) => waiters.push(resolve));
  return true; // the releasing batch hands its slot over
}

function releaseSlot(): void {
  const next = waiters.shift();
  if (next) {
    next(); // slot transferred; activeBatches stays the same
    return;
  }
  activeBatches--;
}

/** Run `task` inside a processing slot; skipped (with a log) when saturated. */
export async function withWebhookSlot(task: () => Promise<void>): Promise<void> {
  if (!(await acquireSlot())) {
    logger.warn(
      { active: activeBatches, queued: waiters.length },
      'Webhook processing is saturated; dropping a payload'
    );
    return;
  }
  try {
    await task();
  } finally {
    releaseSlot();
  }
}
