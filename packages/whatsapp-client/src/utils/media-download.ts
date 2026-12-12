import type { WASocket, WAMessage } from '@whiskeysockets/baileys';
import { downloadMediaMessage } from '@whiskeysockets/baileys';
import type { Logger } from 'pino';

/** Thrown when inbound media is, or turns out to be, over the byte cap. */
export class MediaTooLargeError extends Error {
  constructor(
    readonly limitBytes: number,
    readonly announcedBytes?: number
  ) {
    super(`Media is over the ${limitBytes}-byte limit`);
    this.name = 'MediaTooLargeError';
  }
}

/** Most media downloads running at once; each buffers up to its own byte cap. */
const MAX_CONCURRENT_DOWNLOADS = 4;
/** Most downloads allowed to wait for a slot before new ones are shed. */
const MAX_QUEUED_DOWNLOADS = 32;

let activeDownloads = 0;
const downloadWaiters: Array<() => void> = [];

/** Take a download slot, or refuse when the queue is full (shedding beats OOM). */
async function acquireDownloadSlot(): Promise<void> {
  if (activeDownloads < MAX_CONCURRENT_DOWNLOADS) {
    activeDownloads++;
    return;
  }
  if (downloadWaiters.length >= MAX_QUEUED_DOWNLOADS) {
    throw new Error('Too many concurrent media downloads');
  }
  await new Promise<void>((resolve) => downloadWaiters.push(resolve));
  activeDownloads++;
}

function releaseDownloadSlot(): void {
  activeDownloads--;
  const next = downloadWaiters.shift();
  if (next) next();
}

/** A message's announced `fileLength` (a number, or a protobuf Long) in bytes. */
export function announcedFileLength(
  fileLength: number | { toNumber(): number } | null | undefined
): number | undefined {
  if (fileLength == null) return undefined;
  return typeof fileLength === 'number' ? fileLength : fileLength.toNumber();
}

/**
 * Download inbound media into memory, never more than `maxBytes`.
 *
 * Baileys' 'buffer' mode has no size option and holds the whole decrypted file,
 * so a sender could make this process buffer a huge file before any check ran.
 * Instead: refuse from the announced `fileLength` without any request, then
 * read the decrypted 'stream' and abort the moment it passes the cap (the
 * announced length is sender-controlled, so it can't be the only check).
 */
export async function downloadMediaCapped(
  sock: WASocket,
  msg: WAMessage,
  maxBytes: number,
  announced: number | undefined,
  logger: Logger
): Promise<Buffer> {
  if (announced !== undefined && announced > maxBytes) {
    throw new MediaTooLargeError(maxBytes, announced);
  }

  await acquireDownloadSlot();
  try {
    const stream = await downloadMediaMessage(
      msg,
      'stream',
      {},
      { logger, reuploadRequest: sock.updateMediaMessage }
    );

    const chunks: Buffer[] = [];
    let total = 0;
    try {
      for await (const chunk of stream) {
        const part = chunk as Buffer;
        total += part.length;
        if (total > maxBytes) {
          throw new MediaTooLargeError(maxBytes, announced);
        }
        chunks.push(part);
      }
    } catch (error) {
      stream.destroy();
      throw error;
    }
    return Buffer.concat(chunks, total);
  } finally {
    releaseDownloadSlot();
  }
}
