import * as graphApi from '../services/graph-api.js';
import { logger } from '../logger.js';
import { ALLOWED_MIMETYPES, MAX_FILE_SIZES, sniffImageMime } from '../utils/file-validation.js';

/**
 * Download an image from the Graph API and return it as base64-encoded data.
 *
 * @param mediaId - The Cloud API media ID for the image
 * @returns Base64 data and mimetype, or null on failure
 */
export async function extractImageData(
  mediaId: string
): Promise<{ data: string; mimetype: string } | null> {
  try {
    const { buffer } = await graphApi.downloadMedia(mediaId);

    // The sender controls the declared type; only a real JPEG/PNG/WebP may reach
    // the vision provider, and only under a size the AI API can hold.
    const mimetype = sniffImageMime(buffer);
    if (!mimetype || !ALLOWED_MIMETYPES.image.includes(mimetype)) {
      logger.warn({ mediaId }, 'Image bytes are not a JPEG, PNG or WebP');
      return null;
    }
    if (buffer.length > MAX_FILE_SIZES.image) {
      logger.info({ mediaId, size: buffer.length }, 'Image over the chat size cap');
      return null;
    }

    logger.info({ mediaId, mimetype, size: buffer.length }, 'Image downloaded from Graph API');

    return {
      data: buffer.toString('base64'),
      mimetype,
    };
  } catch (error) {
    logger.error({ error, mediaId }, 'Error extracting image data');
    return null;
  }
}
