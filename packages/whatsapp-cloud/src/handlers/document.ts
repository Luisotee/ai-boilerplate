import * as graphApi from '../services/graph-api.js';
import { logger } from '../logger.js';
import { chatPdfMaxMb, isChatPdfTooLarge } from '../utils/chat-pdf.js';

/**
 * Download a document from the Graph API and return it as base64-encoded data.
 * Only PDF documents are accepted for AI processing; other types are rejected.
 *
 * @param mediaId - The Cloud API media ID for the document
 * @param mimetype - The document MIME type
 * @param filename - The document filename
 * @returns Base64 data, mimetype, and filename; `{ tooLarge: true }` for an
 *   over-cap PDF (so the caller can say so); or null on failure/rejection
 */
export type DocumentDataResult =
  { data: string; mimetype: string; filename: string } | { tooLarge: true };

export async function extractDocumentData(
  mediaId: string,
  mimetype: string,
  filename: string
): Promise<DocumentDataResult | null> {
  try {
    // Only accept PDFs for AI processing
    if (mimetype !== 'application/pdf') {
      logger.warn({ mimetype, filename }, 'Non-PDF document rejected');
      return null;
    }

    const { buffer, mimetype: authoritative } = await graphApi.downloadMedia(mediaId);

    // Gate on the Graph API's own type: only a generic (unset/octet-stream)
    // report falls back to the sender's declaration, so a PNG declared as a PDF
    // is still refused. The size cap runs before the ~33% larger base64 copy.
    const generic = !authoritative || authoritative === 'application/octet-stream';
    const actual = generic ? mimetype : authoritative;
    if (actual !== 'application/pdf') {
      logger.warn({ mimetype: authoritative, filename }, 'Document is not a PDF');
      return null;
    }
    if (isChatPdfTooLarge(buffer.length)) {
      logger.info(
        { mediaId, size: buffer.length, capMb: chatPdfMaxMb() },
        'Document over the chat size cap'
      );
      return { tooLarge: true };
    }

    logger.info(
      { mediaId, mimetype: 'application/pdf', filename, size: buffer.length },
      'Document downloaded from Graph API'
    );

    return {
      data: buffer.toString('base64'),
      mimetype: 'application/pdf',
      filename,
    };
  } catch (error) {
    logger.error({ error, mediaId }, 'Error extracting document data');
    return null;
  }
}
