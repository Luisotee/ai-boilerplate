import * as graphApi from '../services/graph-api.js';
import { fetchWithTimeout } from '../utils/fetch.js';
import { config } from '../config.js';
import { logger } from '../logger.js';
import { ALLOWED_MIMETYPES, MAX_FILE_SIZES, normalizeMimeType } from '../utils/file-validation.js';

/**
 * Download audio from the Graph API and transcribe it via the AI API.
 *
 * @param mediaId - The Cloud API media ID for the audio
 * @param mimetype - The audio MIME type (e.g., "audio/ogg")
 * @returns The transcription text, or null on failure
 */
export async function extractAndTranscribeAudio(
  mediaId: string,
  mimetype: string
): Promise<string | null> {
  try {
    // Step 1: Download audio from Graph API
    const { buffer, mimetype: authoritative } = await graphApi.downloadMedia(mediaId);

    // The Graph API's own type wins over the sender-declared one; only a generic
    // (unset/octet-stream) report falls back to the declaration, and any other
    // type is refused rather than sent to the STT provider under a false label.
    const generic =
      !authoritative || normalizeMimeType(authoritative) === 'application/octet-stream';
    // Meta reports voice notes as `audio/ogg; codecs=opus`: strip the parameters
    // before the allowlist check, or every voice note is refused.
    const actual = normalizeMimeType(generic ? mimetype : authoritative!);
    if (!ALLOWED_MIMETYPES.audio.includes(actual)) {
      logger.warn({ mediaId, mimetype: authoritative }, 'Audio type outside the allowlist');
      return null;
    }
    if (buffer.length > MAX_FILE_SIZES.audio) {
      logger.info({ mediaId, size: buffer.length }, 'Audio over the transcription size cap');
      return null;
    }

    const extension = actual.split('/')[1]?.split(';')[0] || 'ogg';
    const filename = `audio_${Date.now()}.${extension}`;

    logger.info(
      { filename, size: buffer.length, mimetype: actual },
      'Audio downloaded from Graph API'
    );

    // Step 2: Call AI API /transcribe
    const formData = new FormData();
    formData.append('file', new Blob([new Uint8Array(buffer)], { type: actual }), filename);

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
      if (response.status === 503) {
        logger.warn('Transcription service unavailable');
        return null;
      }

      const contentType = response.headers.get('content-type');
      if (contentType?.includes('application/json')) {
        const errorData = await response.json();
        const errorMsg = errorData.detail || 'Transcription failed';
        throw new Error(errorMsg);
      } else {
        await response.text();
        logger.error({ status: response.status }, 'Unexpected transcription error');
        throw new Error(`Transcription failed with status ${response.status}`);
      }
    }

    const result = await response.json();
    const transcription = result.transcription || null;

    logger.info({ transcriptionLength: transcription?.length ?? 0 }, 'Audio transcribed');
    return transcription;
  } catch (error) {
    logger.error({ error, mediaId }, 'Error transcribing audio');
    return null;
  }
}
