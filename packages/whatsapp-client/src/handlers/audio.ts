import type { WASocket, WAMessage } from '@whiskeysockets/baileys';
import { config } from '../config.js';
import { logger } from '../logger.js';
import { fetchWithTimeout } from '../utils/fetch.js';
import { MAX_FILE_SIZES } from '../utils/file-validation.js';
import {
  announcedFileLength,
  downloadMediaCapped,
  MediaTooLargeError,
} from '../utils/media-download.js';

/**
 * Transcribe audio message to text
 * Returns transcription string or null on failure
 */
export async function transcribeAudioMessage(
  sock: WASocket,
  msg: WAMessage
): Promise<string | null> {
  const audioMessage = msg.message?.audioMessage;
  if (!audioMessage) return null;

  try {
    // Download audio from WhatsApp, capped (declared size first, then the stream)
    const buffer = await downloadMediaCapped(
      sock,
      msg,
      MAX_FILE_SIZES.audio,
      announcedFileLength(audioMessage.fileLength),
      logger.child({ module: 'baileys-download' })
    );

    if (!buffer) {
      throw new Error('Failed to download audio');
    }

    const mimetype = audioMessage.mimetype || 'audio/ogg';
    const extension = mimetype.split('/')[1]?.split(';')[0] || 'ogg';
    const filename = `audio_${Date.now()}.${extension}`;

    logger.info({ filename, size: buffer.length, mimetype }, 'Audio downloaded');

    // Transcribe via API
    const transcription = await transcribeAudio(buffer, mimetype, filename);
    logger.info({ transcriptionLength: transcription.length }, 'Audio transcribed');

    return transcription;
  } catch (error) {
    if (error instanceof MediaTooLargeError) {
      logger.info({ limit: error.limitBytes, announced: error.announcedBytes }, 'Audio over cap');
      return null;
    }
    logger.error({ error }, 'Error transcribing audio');
    return null;
  }
}

/**
 * Call transcription API
 */
async function transcribeAudio(
  buffer: Buffer,
  mimetype: string,
  filename: string
): Promise<string> {
  // Copy into a plain Uint8Array: a Node Buffer may be backed by a SharedArrayBuffer,
  // which the DOM BlobPart type rejects (same as the Cloud/Telegram clients).
  const blob = new Blob([new Uint8Array(buffer)], { type: mimetype });
  const formData = new FormData();
  formData.append('file', blob, filename);

  const response = await fetchWithTimeout(
    `${config.aiApiUrl}/transcribe`,
    {
      method: 'POST',
      headers: { 'X-API-Key': config.aiApiKey },
      body: formData,
    },
    config.timeouts.transcription
  );

  if (!response.ok) {
    const contentType = response.headers.get('content-type');
    if (contentType?.includes('application/json')) {
      const errorData = await response.json();
      const errorMsg = errorData.detail || 'Transcription failed';

      if (response.status === 503) {
        logger.error({ status: 503, detail: errorMsg }, 'STT service not configured');
      }

      throw new Error(errorMsg);
    } else {
      const text = await response.text();
      logger.error({ status: response.status }, 'Unexpected transcription error');
      throw new Error(`Transcription failed with status ${response.status}`);
    }
  }

  const { transcription } = await response.json();
  return transcription;
}
