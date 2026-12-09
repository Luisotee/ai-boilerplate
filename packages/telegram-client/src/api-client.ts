import { config } from './config.js';
import { aiApiPollDuration } from './metrics.js';
import { locale } from './locale.js';
import { logger } from './logger.js';
import { fetchWithTimeout } from './utils/fetch.js';

function aiApiHeaders(contentType?: string): Record<string, string> {
  const headers: Record<string, string> = { 'X-API-Key': config.aiApiKey };
  if (contentType) headers['Content-Type'] = contentType;
  return headers;
}

/**
 * Thrown when a reply is not ready within POLL_MAX_DURATION_MS. Not a failure:
 * the AI API pushes the reply through /whatsapp/send-text once it is ready, so
 * handlers tell the user to wait instead of reporting an error.
 */
export class PollTimeoutError extends Error {
  constructor(jobId: string, limit: string) {
    super(`Polling timeout: job ${jobId} exceeded ${limit}`);
    this.name = 'PollTimeoutError';
  }
}

/** Sent when the reply outlives the polling window (it arrives later by push). */
export const LATE_REPLY_NOTICE = locale.lateReplyNotice;

interface ImagePayload {
  data: string; // base64 encoded
  mimetype: string;
}

interface DocumentPayload {
  data: string; // base64 encoded
  mimetype: string;
  filename: string;
}

/** One image to send after the reply text (ai-api `reply_media.py`). */
export interface JobMedia {
  index: number;
  caption: string;
  mimetype: string;
  /** Source URL: only for the text fallback, never fetched by this client. */
  url: string;
}

interface MessageOptions {
  conversationType: 'private' | 'group';
  senderJid?: string;
  senderName?: string;
  /** The conversation's display name — the group's title (never a participant's). */
  profileName?: string;
  saveOnly?: boolean;
  messageId?: string;
  image?: ImagePayload;
  /** Several images sent together (an album): answered in one run. */
  images?: ImagePayload[];
  document?: DocumentPayload;
  isGroupAdmin?: boolean;
  /** A shared location pin (coordinates travel apart from the marker text). */
  location?: { latitude: number; longitude: number };
  /**
   * Called when the AI API reports that the message carried a credential the
   * API scrubbed. The API only knows after reading its state, so the client
   * cannot decide this on its own.
   */
  onContainsCredentials?: () => Promise<unknown>;
  /** Called with the reply images when the job completes with any. */
  onMedia?: (jobId: string, media: JobMedia[]) => void;
}

interface JobStatus {
  job_id: string;
  status: string;
  complete: boolean;
  full_response?: string;
  error?: string;
  // Finished, but delivered another way (pushed late, or merged into another job's reply)
  silent?: boolean;
  media?: JobMedia[] | null;
}

interface EnqueueResponse {
  job_id?: string;
  status?: string;
  message?: string;
  is_command?: boolean;
  response?: string;
  // Duplicate (a platform redelivery of a message already received): send nothing
  duplicate?: boolean;
  /** The AI API removed a credential from this message. */
  contained_credentials?: boolean;
}

interface UserPreferences {
  tts_enabled: boolean;
  tts_language: string;
  stt_language: string | null;
}

/**
 * Forward a message to the AI API — either save-only (group non-mentions)
 * or enqueue-and-poll for a response.
 *
 * `jid` is the synthetic "tg:<chat_id>" string; the AI API stores it in the
 * `whatsapp_jid` column as an opaque identifier.
 */
export async function sendMessageToAI(
  jid: string,
  message: string,
  options: MessageOptions
): Promise<string | null> {
  const {
    conversationType,
    senderJid,
    senderName,
    profileName,
    saveOnly,
    messageId,
    image,
    document,
    onMedia,
  } = options;

  if (saveOnly) {
    logger.info({ jid, saveOnly, conversationType }, 'Saving message only');

    const response = await fetchWithTimeout(
      `${config.aiApiUrl}/chat/save`,
      {
        method: 'POST',
        headers: aiApiHeaders('application/json'),
        body: JSON.stringify({
          whatsapp_jid: jid,
          message,
          sender_jid: senderJid,
          sender_name: senderName,
          profile_name: profileName,
          conversation_type: conversationType,
          whatsapp_message_id: messageId,
        }),
      },
      config.timeouts.default
    );

    if (!response.ok) {
      throw new Error(`AI API error: ${response.status} ${response.statusText}`);
    }
    return '';
  }

  logger.info(
    { jid, conversationType, messageId, hasImage: !!image, hasDocument: !!document },
    'Enqueuing message to AI API'
  );

  const requestBody: Record<string, unknown> = {
    whatsapp_jid: jid,
    message,
    sender_jid: senderJid,
    sender_name: senderName,
    profile_name: profileName,
    conversation_type: conversationType,
    whatsapp_message_id: messageId,
    client_id: 'telegram',
  };

  if (options.isGroupAdmin !== undefined) {
    requestBody.is_group_admin = options.isGroupAdmin;
  }

  if (options.location) {
    requestBody.location = options.location;
  }

  if (image) {
    requestBody.image_data = image.data;
    requestBody.image_mimetype = image.mimetype;
  }

  if (options.images && options.images.length > 0) {
    requestBody.images = options.images;
  }

  if (document) {
    requestBody.document_data = document.data;
    requestBody.document_mimetype = document.mimetype;
    requestBody.document_filename = document.filename;
  }

  const enqueueResponse = await fetchWithTimeout(
    `${config.aiApiUrl}/chat/enqueue`,
    {
      method: 'POST',
      headers: aiApiHeaders('application/json'),
      body: JSON.stringify(requestBody),
    },
    config.timeouts.default
  );

  if (!enqueueResponse.ok) {
    if (enqueueResponse.status === 403) {
      logger.warn({ jid }, 'Message blocked by API whitelist');
      return null;
    }
    throw new Error(`Enqueue failed: ${enqueueResponse.status} ${enqueueResponse.statusText}`);
  }

  const enqueueResult: EnqueueResponse = await enqueueResponse.json();

  // A redelivered message (Baileys offline replay, a webhook retry): the first
  // copy is already being answered, so this one sends nothing.
  if (enqueueResult.duplicate) {
    logger.info({ jid, messageId }, 'Duplicate message ignored');
    return null;
  }

  if (enqueueResult.contained_credentials && options.onContainsCredentials) {
    // Best effort: this only takes the secret off screen.
    await options.onContainsCredentials().catch((error: unknown) => {
      logger.warn({ error }, 'Could not delete a message carrying credentials');
    });
  }

  if (enqueueResult.is_command) {
    logger.info({ jid }, 'Command executed');
    return enqueueResult.response || '';
  }

  const job_id = enqueueResult.job_id;
  if (!job_id) {
    throw new Error('No job_id in enqueue response');
  }

  logger.info({ job_id }, 'Job enqueued, polling for completion');

  const pollTimer = aiApiPollDuration.startTimer();
  let pollStatus: 'success' | 'error' = 'error';
  const startTime = Date.now();
  let iterations = 0;

  try {
    while (iterations < config.polling.maxIterations) {
      const elapsedMs = Date.now() - startTime;
      if (elapsedMs >= config.polling.maxDurationMs) {
        throw new PollTimeoutError(job_id, `${config.polling.maxDurationMs}ms`);
      }

      const statusResponse = await fetchWithTimeout(
        `${config.aiApiUrl}/chat/job/${job_id}`,
        { headers: aiApiHeaders() },
        config.timeouts.polling
      );

      if (!statusResponse.ok) {
        throw new Error(`Job status failed: ${statusResponse.status} ${statusResponse.statusText}`);
      }

      const status: JobStatus = await statusResponse.json();

      if (status.silent) {
        logger.info({ job_id, iterations, elapsedMs }, 'Job finished; reply delivered elsewhere');
        pollStatus = 'success';
        return null;
      }

      if (status.complete) {
        logger.info({ job_id, iterations, elapsedMs }, 'Job completed');
        if (status.media?.length) onMedia?.(job_id, status.media);
        pollStatus = 'success';
        return status.full_response || '';
      }

      // Terminal failure — bail out fast so the user gets the ❌ reaction within
      // ~1s instead of waiting the full polling timeout.
      if (status.status === 'failed') {
        logger.error({ job_id, error: status.error }, 'Job failed');
        throw new Error(status.error || 'AI processing failed');
      }

      iterations++;
      await new Promise((resolve) => setTimeout(resolve, config.polling.intervalMs));
    }

    throw new PollTimeoutError(job_id, `${config.polling.maxIterations} iterations`);
  } finally {
    pollTimer({ status: pollStatus });
  }
}

/** Bytes of reply image `index` of a completed job (already SSRF-checked by ai-api). */
export async function fetchJobMedia(jobId: string, index: number): Promise<Buffer> {
  const response = await fetchWithTimeout(
    `${config.aiApiUrl}/chat/job/${encodeURIComponent(jobId)}/media/${index}`,
    { headers: aiApiHeaders() },
    config.timeouts.default
  );
  if (!response.ok) {
    throw new Error(`Job media failed: ${response.status} ${response.statusText}`);
  }
  return Buffer.from(await response.arrayBuffer());
}

export async function getUserPreferences(jid: string): Promise<UserPreferences | null> {
  try {
    const response = await fetchWithTimeout(
      `${config.aiApiUrl}/preferences/${encodeURIComponent(jid)}`,
      { headers: aiApiHeaders() },
      config.timeouts.default
    );
    if (!response.ok) {
      logger.debug({ jid, status: response.status }, 'Failed to fetch preferences');
      return null;
    }
    return response.json();
  } catch (error) {
    logger.warn({ jid, error }, 'Error fetching user preferences');
    return null;
  }
}

export interface SharedContact {
  phone: string;
  /** `user_id` carried on the shared contact card, if the contact is on Telegram. */
  contactUserId?: number;
  /** `ctx.from.id` of the sender. */
  senderUserId?: number;
}

/**
 * Ask the AI API to auto-link this Telegram account to the WhatsApp account
 * owning the shared phone (POST /chat/link-phone). The client makes NO
 * authorization decision: both ids are forwarded verbatim and the API refuses
 * unless they match (anti-hijack) and every other rule holds.
 *
 * Returns the user-facing reply, or null on a transport/HTTP failure.
 */
export async function linkPhone(jid: string, contact: SharedContact): Promise<string | null> {
  try {
    const response = await fetchWithTimeout(
      `${config.aiApiUrl}/chat/link-phone`,
      {
        method: 'POST',
        headers: aiApiHeaders('application/json'),
        body: JSON.stringify({
          whatsapp_jid: jid,
          phone: contact.phone,
          contact_user_id: contact.contactUserId,
          sender_user_id: contact.senderUserId,
        }),
      },
      config.timeouts.default
    );

    if (!response.ok) {
      logger.warn({ jid, status: response.status }, 'link-phone request failed');
      return null;
    }

    const body: { response?: string } = await response.json();
    return body.response ?? '';
  } catch (error) {
    logger.error({ jid, error }, 'Error calling link-phone');
    return null;
  }
}

export async function textToSpeech(text: string, jid: string): Promise<Buffer | null> {
  try {
    logger.info({ jid, textLength: text.length }, 'Requesting TTS');

    const response = await fetchWithTimeout(
      `${config.aiApiUrl}/tts`,
      {
        method: 'POST',
        headers: aiApiHeaders('application/json'),
        body: JSON.stringify({ text, whatsapp_jid: jid }),
      },
      config.timeouts.tts
    );

    if (!response.ok) {
      logger.warn({ jid, status: response.status }, 'TTS request failed');
      return null;
    }

    const arrayBuffer = await response.arrayBuffer();
    logger.info({ jid, audioSize: arrayBuffer.byteLength }, 'TTS audio received');
    return Buffer.from(arrayBuffer);
  } catch (error) {
    logger.error({ jid, error }, 'Error generating TTS');
    return null;
  }
}

/**
 * Download an audio buffer from Telegram and POST it to the AI API's
 * /transcribe endpoint. Returns the transcription text or null.
 */
export async function transcribeAudio(
  buffer: Buffer,
  mimetype: string,
  filename: string
): Promise<string | null> {
  try {
    const formData = new FormData();
    formData.append('file', new Blob([new Uint8Array(buffer)], { type: mimetype }), filename);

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
        const errorData = (await response.json()) as { detail?: string };
        throw new Error(errorData.detail || 'Transcription failed');
      }
      const text = await response.text();
      logger.error({ status: response.status }, 'Unexpected transcription error');
      throw new Error(`Transcription failed with status ${response.status}`);
    }

    const result = (await response.json()) as { transcription?: string };
    return result.transcription || null;
  } catch (error) {
    logger.error({ error }, 'Error transcribing audio');
    return null;
  }
}

export interface MessageEvent {
  whatsappJid: string;
  messageId: string;
  /** Who deleted/edited it (group participant), resolved like on save. */
  senderJid?: string;
  phone?: string;
}

/**
 * Forward a platform edit or revoke to the AI API (`/chat/edit`,
 * `/chat/revoke`), which updates or deletes the saved copy. Best-effort:
 * returns the number of rows changed, or null on any failure (never throws),
 * so a history-maintenance hiccup can't affect message handling.
 */
async function postMessageEvent(
  path: '/chat/edit' | '/chat/revoke',
  body: Record<string, unknown>
): Promise<number | null> {
  try {
    const response = await fetchWithTimeout(
      `${config.aiApiUrl}${path}`,
      { method: 'POST', headers: aiApiHeaders('application/json'), body: JSON.stringify(body) },
      config.timeouts.default
    );
    if (!response.ok) {
      logger.warn({ path, status: response.status }, 'Message event not applied');
      return null;
    }
    const data = (await response.json()) as { changed?: number };
    return data.changed ?? 0;
  } catch (error) {
    logger.warn({ path, error }, 'Failed to forward message event');
    return null;
  }
}

export function editMessage(event: MessageEvent, newText: string): Promise<number | null> {
  return postMessageEvent('/chat/edit', {
    whatsapp_jid: event.whatsappJid,
    whatsapp_message_id: event.messageId,
    message: newText,
    sender_jid: event.senderJid,
    phone: event.phone,
  });
}
