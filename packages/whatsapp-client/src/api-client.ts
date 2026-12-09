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
  /** Display name of the conversation: contact pushName, or group subject. */
  profileName?: string;
  saveOnly?: boolean;
  messageId?: string;
  image?: ImagePayload;
  document?: DocumentPayload;
  isGroupAdmin?: boolean;
  phone?: string;
  whatsappLid?: string;
  /** A shared location pin (coordinates travel apart from the marker text). */
  location?: { latitude: number; longitude: number };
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
  // Regular job response
  job_id?: string;
  status?: string;
  message?: string;
  // Command response
  is_command?: boolean;
  response?: string;
  // Duplicate (a platform redelivery of a message already received): send nothing
  duplicate?: boolean;
}

interface UserPreferences {
  tts_enabled: boolean;
  tts_language: string;
  stt_language: string | null;
}

export async function sendMessageToAI(
  whatsappJid: string,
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
    isGroupAdmin,
    phone,
    whatsappLid,
    onMedia,
  } = options;

  // Handle save-only endpoint separately
  if (saveOnly) {
    logger.info({ whatsappJid, saveOnly, conversationType }, 'Saving message only');

    const response = await fetchWithTimeout(
      `${config.aiApiUrl}/chat/save`,
      {
        method: 'POST',
        headers: aiApiHeaders('application/json'),
        body: JSON.stringify({
          whatsapp_jid: whatsappJid,
          message,
          sender_jid: senderJid,
          sender_name: senderName,
          profile_name: profileName,
          conversation_type: conversationType,
          whatsapp_message_id: messageId,
          phone,
          whatsapp_lid: whatsappLid,
        }),
      },
      config.timeouts.default
    );

    if (!response.ok) {
      throw new Error(`AI API error: ${response.status} ${response.statusText}`);
    }

    return '';
  }

  // Step 1: Enqueue message
  logger.info(
    { whatsappJid, conversationType, messageId, hasImage: !!image, hasDocument: !!document },
    'Enqueuing message to AI API'
  );

  const requestBody: Record<string, unknown> = {
    whatsapp_jid: whatsappJid,
    message,
    sender_jid: senderJid,
    sender_name: senderName,
    profile_name: profileName,
    conversation_type: conversationType,
    whatsapp_message_id: messageId,
    phone,
    whatsapp_lid: whatsappLid,
    client_id: 'baileys',
  };

  // Add group admin status if available (for admin-only commands)
  if (isGroupAdmin !== undefined) {
    requestBody.is_group_admin = isGroupAdmin;
  }

  // Add image data if present
  if (image) {
    requestBody.image_data = image.data;
    requestBody.image_mimetype = image.mimetype;
  }

  // Add document data if present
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
      logger.warn({ whatsappJid }, 'Message blocked by API whitelist');
      return null;
    }
    throw new Error(`Enqueue failed: ${enqueueResponse.status} ${enqueueResponse.statusText}`);
  }

  const enqueueResult: EnqueueResponse = await enqueueResponse.json();

  // A redelivered message (Baileys offline replay, a webhook retry): the first
  // copy is already being answered, so this one sends nothing.
  if (enqueueResult.duplicate) {
    logger.info({ whatsappJid, messageId }, 'Duplicate message ignored');
    return null;
  }

  // Handle command response (e.g., /settings, /tts on, /help)
  if (enqueueResult.is_command) {
    logger.info({ whatsappJid }, 'Command executed');
    return enqueueResult.response || '';
  }

  const job_id = enqueueResult.job_id;
  if (!job_id) {
    throw new Error('No job_id in enqueue response');
  }

  logger.info({ job_id }, 'Job enqueued, polling for completion');

  // Step 2: Poll until complete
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

export async function getUserPreferences(whatsappJid: string): Promise<UserPreferences | null> {
  try {
    const response = await fetchWithTimeout(
      `${config.aiApiUrl}/preferences/${encodeURIComponent(whatsappJid)}`,
      { headers: aiApiHeaders() },
      config.timeouts.default
    );
    if (!response.ok) {
      logger.debug({ whatsappJid, status: response.status }, 'Failed to fetch preferences');
      return null;
    }
    return response.json();
  } catch (error) {
    logger.warn({ whatsappJid, error }, 'Error fetching user preferences');
    return null;
  }
}

export async function textToSpeech(text: string, whatsappJid: string): Promise<Buffer | null> {
  try {
    logger.info({ whatsappJid, textLength: text.length }, 'Requesting TTS');

    const response = await fetchWithTimeout(
      `${config.aiApiUrl}/tts`,
      {
        method: 'POST',
        headers: aiApiHeaders('application/json'),
        body: JSON.stringify({ text, whatsapp_jid: whatsappJid }),
      },
      config.timeouts.tts
    );

    if (!response.ok) {
      logger.warn({ whatsappJid, status: response.status }, 'TTS request failed');
      return null;
    }

    const arrayBuffer = await response.arrayBuffer();
    logger.info({ whatsappJid, audioSize: arrayBuffer.byteLength }, 'TTS audio received');
    return Buffer.from(arrayBuffer);
  } catch (error) {
    logger.error({ whatsappJid, error }, 'Error generating TTS');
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

export function revokeMessage(event: MessageEvent, isGroupAdmin?: boolean): Promise<number | null> {
  return postMessageEvent('/chat/revoke', {
    whatsapp_jid: event.whatsappJid,
    whatsapp_message_id: event.messageId,
    sender_jid: event.senderJid,
    is_group_admin: isGroupAdmin,
    phone: event.phone,
  });
}
