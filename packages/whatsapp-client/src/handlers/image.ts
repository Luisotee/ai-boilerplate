import type { WASocket, WAMessage } from '@whiskeysockets/baileys';
import { logger } from '../logger.js';
import { MAX_FILE_SIZES } from '../utils/file-validation.js';
import {
  announcedFileLength,
  downloadMediaCapped,
  MediaTooLargeError,
} from '../utils/media-download.js';

export interface ImageData {
  buffer: Buffer;
  mimetype: string;
  caption: string | null;
}

/**
 * Download and extract image data from a WhatsApp message
 * Returns image buffer, mimetype, and caption (if any)
 */
export async function extractImageData(sock: WASocket, msg: WAMessage): Promise<ImageData | null> {
  const imageMessage = msg.message?.imageMessage;
  if (!imageMessage) return null;

  try {
    // Download image from WhatsApp, capped (declared size first, then the stream)
    const buffer = await downloadMediaCapped(
      sock,
      msg,
      MAX_FILE_SIZES.image,
      announcedFileLength(imageMessage.fileLength),
      logger.child({ module: 'baileys-download' })
    );

    if (!buffer) {
      throw new Error('Failed to download image');
    }

    const mimetype = imageMessage.mimetype || 'image/jpeg';
    const caption = imageMessage.caption || null;

    logger.info({ size: buffer.length, mimetype, hasCaption: !!caption }, 'Image downloaded');

    return {
      buffer: buffer as Buffer,
      mimetype,
      caption,
    };
  } catch (error) {
    if (error instanceof MediaTooLargeError) {
      logger.info({ limit: error.limitBytes, announced: error.announcedBytes }, 'Image over cap');
      return null;
    }
    logger.error({ error }, 'Error downloading image');
    return null;
  }
}
