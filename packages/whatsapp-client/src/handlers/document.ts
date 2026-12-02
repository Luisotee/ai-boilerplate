import type { WASocket, WAMessage } from '@whiskeysockets/baileys';
import { logger } from '../logger.js';
import { chatPdfMaxMb } from '../utils/chat-pdf.js';
import {
  announcedFileLength,
  downloadMediaCapped,
  MediaTooLargeError,
} from '../utils/media-download.js';

export interface DocumentData {
  buffer: Buffer;
  mimetype: string;
  filename: string;
  caption: string | null;
}

/**
 * Download and extract document data from a WhatsApp message
 * Returns document buffer, mimetype, filename, and caption (if any).
 * Throws `MediaTooLargeError` when it is over the chat PDF cap.
 */
export async function extractDocumentData(
  sock: WASocket,
  msg: WAMessage
): Promise<DocumentData | null> {
  const documentMessage = msg.message?.documentMessage;
  if (!documentMessage) return null;

  try {
    // Download document from WhatsApp, capped at the chat PDF size (declared
    // size first, then the stream): only PDFs are read, so no document may
    // exceed it.
    const buffer = await downloadMediaCapped(
      sock,
      msg,
      chatPdfMaxMb() * 1024 * 1024,
      announcedFileLength(documentMessage.fileLength),
      logger.child({ module: 'baileys-download' })
    );

    if (!buffer) {
      throw new Error('Failed to download document');
    }

    const mimetype = documentMessage.mimetype || 'application/pdf';
    const filename = documentMessage.fileName || `document_${Date.now()}.pdf`;
    const caption = documentMessage.caption || null;

    logger.info(
      { size: buffer.length, mimetype, filename, hasCaption: !!caption },
      'Document downloaded'
    );

    return {
      buffer: buffer as Buffer,
      mimetype,
      filename,
      caption,
    };
  } catch (error) {
    // The caller answers an oversized PDF with the "too large" reply.
    if (error instanceof MediaTooLargeError) throw error;
    logger.error({ error }, 'Error downloading document');
    return null;
  }
}
