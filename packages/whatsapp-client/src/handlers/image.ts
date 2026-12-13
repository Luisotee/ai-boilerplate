import type { WASocket, WAMessage } from '@whiskeysockets/baileys';
import { logger } from '../logger.js';
import {
  ALLOWED_MIMETYPES,
  MAX_FILE_SIZES,
  normalizeMimeType,
  sniffImageMime,
} from '../utils/file-validation.js';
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

    // The sender declares the type; the vision provider gets it, so only a real
    // JPEG/PNG/WebP may pass (declared allowlist AND magic bytes).
    const declared = imageMessage.mimetype || 'image/jpeg';
    if (!ALLOWED_MIMETYPES.image.includes(normalizeMimeType(declared))) {
      logger.warn({ mimetype: declared }, 'Image declared a type outside the allowlist');
      return null;
    }
    const mimetype = sniffImageMime(buffer);
    if (!mimetype) {
      logger.warn({ declared }, 'Image bytes are not a JPEG, PNG or WebP');
      return null;
    }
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
