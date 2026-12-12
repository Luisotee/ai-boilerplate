/**
 * Meta Graph API HTTP client for the WhatsApp Cloud API.
 *
 * All outbound WhatsApp interactions (send messages, upload/download media,
 * mark-as-read) go through this module.
 *
 * Base URL pattern: https://graph.facebook.com/{version}/{phone_number_id}/messages
 * Auth: Bearer token via META_ACCESS_TOKEN
 */

import { config } from '../config.js';
import { GraphApiError } from '../errors/GraphApiError.js';
import { logger } from '../logger.js';
import { fetchWithTimeout } from '../utils/fetch.js';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface GraphApiResponse {
  messaging_product: string;
  contacts?: { input: string; wa_id: string }[];
  messages?: { id: string }[];
}

interface MediaUploadResponse {
  id: string;
}

interface MediaUrlResponse {
  url: string;
  mime_type: string;
  sha256: string;
  file_size: number;
  id: string;
  messaging_product: string;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const { phoneNumberId, accessToken, graphApiVersion, graphApiBaseUrl } = config.meta;

/**
 * Build the messages endpoint URL.
 */
function getMessagesUrl(): string {
  return `${graphApiBaseUrl}/${graphApiVersion}/${phoneNumberId}/messages`;
}

/**
 * Build authorization and content-type headers.
 */
function getHeaders(contentType = 'application/json'): Record<string, string> {
  return {
    Authorization: `Bearer ${accessToken}`,
    'Content-Type': contentType,
  };
}

/**
 * Send a message via the Graph API.
 * Shared POST logic with structured error handling.
 *
 * @returns The message ID returned by the API.
 */
async function sendMessage(to: string, messageBody: Record<string, unknown>): Promise<string> {
  const url = getMessagesUrl();
  const body = {
    messaging_product: 'whatsapp',
    to,
    ...messageBody,
  };

  logger.debug({ to, type: messageBody.type }, 'Sending message via Graph API');

  const response = await fetchWithTimeout(
    url,
    {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(body),
    },
    config.timeouts.default
  );

  if (!response.ok) {
    const errorBody = await response.text();
    logger.error({ status: response.status, body: errorBody, to }, 'Graph API message send failed');
    throw new GraphApiError(response.status, errorBody);
  }

  const data = (await response.json()) as GraphApiResponse;
  const messageId = data.messages?.[0]?.id || '';

  logger.debug({ messageId, to }, 'Message sent successfully');
  return messageId;
}

// ---------------------------------------------------------------------------
// Public API — Sending messages
// ---------------------------------------------------------------------------

/**
 * Send a text message.
 * Optionally quote/reply to a specific message via the context parameter.
 */
export async function sendText(
  to: string,
  text: string,
  context?: { message_id: string }
): Promise<string> {
  const body: Record<string, unknown> = {
    type: 'text',
    text: { body: text },
  };
  if (context) {
    body.context = context;
  }
  return sendMessage(to, body);
}

/**
 * Send a reaction emoji to a specific message.
 */
export async function sendReaction(to: string, messageId: string, emoji: string): Promise<void> {
  await sendMessage(to, {
    type: 'reaction',
    reaction: {
      message_id: messageId,
      emoji,
    },
  });
}

/**
 * Send a location message.
 */
export async function sendLocation(
  to: string,
  latitude: number,
  longitude: number,
  name?: string,
  address?: string
): Promise<string> {
  return sendMessage(to, {
    type: 'location',
    location: {
      latitude,
      longitude,
      ...(name && { name }),
      ...(address && { address }),
    },
  });
}

/**
 * Send a contact card.
 */
export async function sendContact(
  to: string,
  contactName: string,
  contactPhone: string,
  contactEmail?: string,
  contactOrg?: string
): Promise<string> {
  const contact: Record<string, unknown> = {
    name: { formatted_name: contactName },
    phones: [{ phone: contactPhone, type: 'CELL' }],
  };

  if (contactEmail) {
    contact.emails = [{ email: contactEmail, type: 'WORK' }];
  }
  if (contactOrg) {
    contact.org = { company: contactOrg };
  }

  return sendMessage(to, {
    type: 'contacts',
    contacts: [contact],
  });
}

// ---------------------------------------------------------------------------
// Public API — Media messages
// ---------------------------------------------------------------------------

/**
 * Send an image message. Uploads the buffer first, then sends with media_id.
 */
export async function sendImage(
  to: string,
  buffer: Buffer,
  mimetype: string,
  caption?: string
): Promise<string> {
  const mediaId = await uploadMedia(buffer, mimetype, 'image');
  const image: Record<string, unknown> = { id: mediaId };
  if (caption) {
    image.caption = caption;
  }
  return sendMessage(to, { type: 'image', image });
}

/**
 * Send a document message. Uploads the buffer first, then sends with media_id.
 */
export async function sendDocument(
  to: string,
  buffer: Buffer,
  mimetype: string,
  filename: string,
  caption?: string
): Promise<string> {
  const mediaId = await uploadMedia(buffer, mimetype, filename);
  const document: Record<string, unknown> = { id: mediaId, filename };
  if (caption) {
    document.caption = caption;
  }
  return sendMessage(to, { type: 'document', document });
}

/**
 * Send an audio message. Uploads the buffer first, then sends with media_id.
 */
export async function sendAudio(to: string, buffer: Buffer, mimetype: string): Promise<string> {
  const mediaId = await uploadMedia(buffer, mimetype, 'audio');
  return sendMessage(to, { type: 'audio', audio: { id: mediaId } });
}

/**
 * Send a video message. Uploads the buffer first, then sends with media_id.
 */
export async function sendVideo(
  to: string,
  buffer: Buffer,
  mimetype: string,
  caption?: string
): Promise<string> {
  const mediaId = await uploadMedia(buffer, mimetype, 'video');
  const video: Record<string, unknown> = { id: mediaId };
  if (caption) {
    video.caption = caption;
  }
  return sendMessage(to, { type: 'video', video });
}

// ---------------------------------------------------------------------------
// Public API — Read receipts
// ---------------------------------------------------------------------------

/**
 * Mark a message as read.
 */
export async function markAsRead(messageId: string): Promise<void> {
  const url = getMessagesUrl();
  const body = {
    messaging_product: 'whatsapp',
    status: 'read',
    message_id: messageId,
  };

  logger.debug({ messageId }, 'Marking message as read');

  const response = await fetchWithTimeout(
    url,
    {
      method: 'POST',
      headers: getHeaders(),
      body: JSON.stringify(body),
    },
    config.timeouts.default
  );

  if (!response.ok) {
    const errorBody = await response.text();
    logger.error(
      { status: response.status, body: errorBody, messageId },
      'Failed to mark message as read'
    );
    throw new Error(`Graph API error ${response.status}`);
  }

  logger.debug({ messageId }, 'Message marked as read');
}

/**
 * Mark a message as read and show a typing indicator.
 * The indicator dismisses automatically when a response is sent or after 25 seconds.
 * Non-fatal: logs a warning on failure instead of throwing.
 */
export async function sendTypingIndicator(messageId: string): Promise<void> {
  const url = getMessagesUrl();
  const body = {
    messaging_product: 'whatsapp',
    status: 'read',
    message_id: messageId,
    typing_indicator: { type: 'text' },
  };

  logger.debug({ messageId }, 'Sending typing indicator');

  try {
    const response = await fetchWithTimeout(
      url,
      {
        method: 'POST',
        headers: getHeaders(),
        body: JSON.stringify(body),
      },
      config.timeouts.default
    );

    if (!response.ok) {
      const errorBody = await response.text();
      logger.error(
        { status: response.status, body: errorBody, messageId },
        'Typing indicator rejected by Meta'
      );
      return;
    }

    logger.info({ messageId, status: response.status }, 'Typing indicator sent');
  } catch (error) {
    logger.error({ error, messageId }, 'Typing indicator request failed');
  }
}

// ---------------------------------------------------------------------------
// Public API — Media upload / download
// ---------------------------------------------------------------------------

/**
 * Upload a media file to the Graph API.
 *
 * POST ${baseUrl}/${version}/${phoneNumberId}/media
 * Body: multipart/form-data with messaging_product, type, and file fields.
 *
 * @returns The media ID for use in message sends.
 */
export async function uploadMedia(
  buffer: Buffer,
  mimetype: string,
  filename?: string
): Promise<string> {
  const url = `${graphApiBaseUrl}/${graphApiVersion}/${phoneNumberId}/media`;

  const formData = new FormData();
  formData.append('messaging_product', 'whatsapp');
  formData.append('type', mimetype);
  formData.append(
    'file',
    new Blob([new Uint8Array(buffer)], { type: mimetype }),
    filename || 'file'
  );

  logger.debug({ mimetype, size: buffer.length }, 'Uploading media to Graph API');

  const response = await fetchWithTimeout(
    url,
    {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${accessToken}`,
        // Content-Type is set automatically for FormData
      },
      body: formData,
    },
    config.timeouts.default
  );

  if (!response.ok) {
    const errorBody = await response.text();
    logger.error({ status: response.status, body: errorBody }, 'Media upload failed');
    throw new Error(`Graph API media upload error ${response.status}: ${errorBody}`);
  }

  const data = (await response.json()) as MediaUploadResponse;
  logger.debug({ mediaId: data.id }, 'Media uploaded successfully');
  return data.id;
}

const MEDIA_HOST_SUFFIXES = ['.facebook.com', '.fbsbx.com', '.fbcdn.net', '.whatsapp.net'];
/** Largest media file read into memory (the multipart upload cap is the same). */
const MAX_MEDIA_DOWNLOAD_BYTES = 50 * 1024 * 1024;

/**
 * Whether `url` is an https URL on Meta's own hosts (or the configured Graph host).
 *
 * The media URL comes out of a JSON answer and is fetched with the access token in
 * the `Authorization` header, so it must never point at a host outside Meta.
 */
export function isAllowedMediaUrl(url: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  if (parsed.protocol !== 'https:') return false;
  const host = parsed.hostname.toLowerCase();
  let graphHost = '';
  try {
    graphHost = new URL(graphApiBaseUrl).hostname.toLowerCase();
  } catch {
    // an unparsable base URL allows nothing extra
  }
  return (
    host === graphHost ||
    MEDIA_HOST_SUFFIXES.some((suffix) => host === suffix.slice(1) || host.endsWith(suffix))
  );
}

/** Most redirects a media fetch may follow; each hop is re-validated. */
const MAX_MEDIA_REDIRECTS = 2;
/** Error bodies are for logs only: never buffer more than this. */
const MAX_ERROR_BODY_BYTES = 64 * 1024;

/**
 * Fetch a Graph/Meta URL without letting a redirect escape the Meta host
 * allowlist: every hop's Location is validated with `isAllowedMediaUrl` before
 * it is followed (`fetch`'s default would follow anywhere).
 */
async function fetchMediaUrl(
  url: string,
  options: RequestInit,
  timeoutMs: number
): Promise<Response> {
  let current = url;
  for (let hop = 0; ; hop += 1) {
    const response = await fetchWithTimeout(current, { ...options, redirect: 'manual' }, timeoutMs);
    if (response.status < 300 || response.status >= 400) return response;
    const location = response.headers.get('location');
    await response.body?.cancel().catch(() => undefined);
    if (!location) {
      throw new Error('Graph API media redirect without a Location header');
    }
    const next = new URL(location, current).toString();
    if (!isAllowedMediaUrl(next)) {
      throw new Error('Graph API media redirect left the Meta host allowlist');
    }
    if (hop >= MAX_MEDIA_REDIRECTS) {
      throw new Error('Graph API media redirect chain is too long');
    }
    current = next;
  }
}

/** Read at most `MAX_ERROR_BODY_BYTES` of an error body, for the log line. */
async function readErrorBody(response: Response): Promise<string> {
  if (!response.body) return '';
  const reader = response.body.getReader();
  const chunks: Buffer[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    const remaining = MAX_ERROR_BODY_BYTES - total;
    const slice = value.byteLength > remaining ? value.subarray(0, remaining) : value;
    chunks.push(Buffer.from(slice));
    total += slice.byteLength;
    if (total >= MAX_ERROR_BODY_BYTES) {
      await reader.cancel().catch(() => undefined);
      break;
    }
  }
  return Buffer.concat(chunks, total).toString('utf8');
}

/**
 * Download a media file from the Graph API.
 *
 * Two-step process:
 * 1. GET ${baseUrl}/${version}/${mediaId} → returns { url: "..." }
 * 2. GET the URL with auth headers → returns binary data
 *
 * @returns The file buffer and its mimetype.
 */
export async function downloadMedia(
  mediaId: string
): Promise<{ buffer: Buffer; mimetype: string }> {
  if (!/^\d{1,40}$/.test(mediaId)) {
    logger.error('Graph API media id refused: not 1-40 digits');
    throw new Error('Invalid media id');
  }

  // Step 1: Get the media URL
  const metadataUrl = `${graphApiBaseUrl}/${graphApiVersion}/${mediaId}`;

  logger.debug({ mediaId }, 'Fetching media URL from Graph API');

  const metadataResponse = await fetchMediaUrl(
    metadataUrl,
    {
      method: 'GET',
      headers: {
        Authorization: `Bearer ${accessToken}`,
      },
    },
    config.timeouts.default
  );

  if (!metadataResponse.ok) {
    const errorBody = await readErrorBody(metadataResponse);
    logger.error(
      { status: metadataResponse.status, body: errorBody, mediaId },
      'Failed to fetch media metadata'
    );
    throw new Error(`Graph API media metadata error ${metadataResponse.status}: ${errorBody}`);
  }

  const metadata = (await metadataResponse.json()) as MediaUrlResponse;

  // Step 2: Download the actual file
  if (typeof metadata.url !== 'string' || !isAllowedMediaUrl(metadata.url)) {
    logger.error({ mediaId }, 'Graph API media URL refused: not an https URL on a Meta host');
    throw new Error('Graph API returned a media URL outside Meta hosts');
  }
  logger.debug({ mediaId }, 'Downloading media binary');

  const fileResponse = await fetchMediaUrl(
    metadata.url,
    {
      method: 'GET',
      headers: {
        Authorization: `Bearer ${accessToken}`,
      },
    },
    config.timeouts.default
  );

  if (!fileResponse.ok) {
    const errorBody = await readErrorBody(fileResponse);
    logger.error(
      { status: fileResponse.status, body: errorBody, mediaId },
      'Failed to download media file'
    );
    throw new Error(`Graph API media download error ${fileResponse.status}: ${errorBody}`);
  }

  const announced = Number(fileResponse.headers.get('content-length'));
  if (Number.isFinite(announced) && announced > MAX_MEDIA_DOWNLOAD_BYTES) {
    throw new Error(`Media file too large (${announced} bytes)`);
  }
  // Read as a stream and stop past the cap: a chunked response carries no
  // Content-Length, and arrayBuffer() would buffer all of it first.
  const chunks: Buffer[] = [];
  let total = 0;
  if (fileResponse.body) {
    const reader = fileResponse.body.getReader();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_MEDIA_DOWNLOAD_BYTES) {
        await reader.cancel();
        throw new Error(`Media file too large (over ${MAX_MEDIA_DOWNLOAD_BYTES} bytes)`);
      }
      chunks.push(Buffer.from(value));
    }
  }
  const buffer = Buffer.concat(chunks, total);
  const mimetype =
    metadata.mime_type || fileResponse.headers.get('content-type') || 'application/octet-stream';

  logger.debug({ mediaId, mimetype, size: buffer.length }, 'Media downloaded successfully');

  return { buffer, mimetype };
}

// ---------------------------------------------------------------------------
// Public API — Display Phone Number (bot contact)
// ---------------------------------------------------------------------------

let cachedDisplayPhoneNumber: string | null | undefined = undefined;

/**
 * Extract bare digits from a display phone number string (e.g. "+55 61 99999-9999" -> "5561999999999").
 * Returns null if displayPhoneNumber is missing or contains no digits.
 */
export function parseDisplayPhoneNumber(displayPhoneNumber?: string | null): string | null {
  if (!displayPhoneNumber) {
    return null;
  }
  const digits = displayPhoneNumber.replace(/\D/g, '');
  return digits || null;
}

export function setDisplayPhoneNumber(phone: string | null): void {
  cachedDisplayPhoneNumber = phone;
}

/**
 * Fetch and cache the business display phone number from Graph API.
 * Calls GET https://graph.facebook.com/{version}/{phoneNumberId}?fields=display_phone_number
 */
export async function getDisplayPhoneNumber(): Promise<string | null> {
  if (cachedDisplayPhoneNumber !== undefined) {
    return cachedDisplayPhoneNumber;
  }

  const { graphApiBaseUrl, graphApiVersion, phoneNumberId, accessToken } = config.meta;
  if (!phoneNumberId || !accessToken) {
    return null;
  }

  const url = `${graphApiBaseUrl}/${graphApiVersion}/${phoneNumberId}?fields=display_phone_number`;
  try {
    const response = await fetchWithTimeout(
      url,
      {
        method: 'GET',
        headers: {
          Authorization: `Bearer ${accessToken}`,
        },
      },
      config.timeouts.default
    );

    if (!response.ok) {
      const errorBody = await response.text();
      logger.warn(
        { status: response.status, body: errorBody },
        'Failed to fetch display phone number from Graph API'
      );
      return null;
    }

    const data = (await response.json()) as { display_phone_number?: string };
    const digits = parseDisplayPhoneNumber(data.display_phone_number);
    // Cache the result even if null (200 OK with no display_phone_number means fetched, no number)
    cachedDisplayPhoneNumber = digits;
    return digits;
  } catch (error) {
    logger.warn({ error }, 'Error fetching display phone number from Graph API');
    return null;
  }
}

export function _resetDisplayPhoneNumberCacheForTests(): void {
  cachedDisplayPhoneNumber = undefined;
}
