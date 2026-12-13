import type { FastifyInstance, FastifyRequest, FastifyReply } from 'fastify';
import { config } from '../config.js';
import { locale } from '../locale.js';
import { logger } from '../logger.js';
import { secretsMatch, verifyWebhookSignature } from '../utils/webhook-signature.js';
import {
  extractMessages,
  getSenderPhone,
  getSenderName,
  getMessageText,
  getMediaId,
  getDocumentFilename,
} from '../utils/message.js';
import type { WebhookBody, WebhookLocationMessage } from '../utils/message.js';
import { WebhookBodySchema } from '../schemas/webhook.js';
import { sendReaction, sendText, sendTypingIndicator } from '../services/graph-api.js';
import { handleTextMessage } from '../handlers/text.js';
import { messagesReceived } from '../metrics.js';
import { extractAndTranscribeAudio } from '../handlers/audio.js';
import { extractImageData } from '../handlers/image.js';
import { extractDocumentData } from '../handlers/document.js';
import { base64DecodedSize, chatPdfTooLargeText, isChatPdfTooLarge } from '../utils/chat-pdf.js';
import { isWhitelisted } from '../utils/whitelist.js';
import { getLiveWhitelist } from '../services/live-whitelist.js';
import { phoneToJid } from '../utils/jid.js';
import { allowUnauthenticatedRequest } from '../utils/unauth-budget.js';
import {
  releaseSenderSlot,
  releaseWebhookBatchSlot,
  reserveSenderSlot,
  reserveWebhookBatchSlot,
} from '../utils/webhook-limits.js';
import { isFirstDelivery } from '../utils/seen-messages.js';

// One whitelisted sender's messages per minute; a human chat stays far below it.
const MAX_MESSAGES_PER_SENDER_PER_MINUTE = 30;

export async function registerWebhookRoutes(app: FastifyInstance) {
  // ==================== GET /webhook — Meta verification ====================
  app.get(
    '/webhook',
    {
      schema: {
        tags: ['Webhook'],
        description: 'Meta webhook verification endpoint',
        querystring: {
          type: 'object',
          properties: {
            'hub.mode': { type: 'string' },
            'hub.verify_token': { type: 'string' },
            'hub.challenge': { type: 'string' },
          },
        },
      },
      // Skip Zod validation for this route — plain JSON Schema for query params
      validatorCompiler: () => {
        return function (data) {
          return { value: data };
        };
      },
      serializerCompiler: () => {
        return function (data) {
          return typeof data === 'string' ? data : JSON.stringify(data);
        };
      },
    },
    async (
      request: FastifyRequest<{
        Querystring: { 'hub.mode'?: string; 'hub.verify_token'?: string; 'hub.challenge'?: string };
      }>,
      reply: FastifyReply
    ) => {
      const mode = request.query['hub.mode'];
      const token = request.query['hub.verify_token'];
      const challenge = request.query['hub.challenge'];

      logger.info(
        { mode, hasToken: !!token, hasChallenge: !!challenge },
        'Webhook verification request'
      );

      const tokenMatches = secretsMatch(token, config.meta.webhookVerifyToken);
      if (mode === 'subscribe' && tokenMatches) {
        logger.info('Webhook verification successful');
        return reply
          .code(200)
          .type('text/plain')
          .send(challenge || '');
      }

      logger.warn({ mode, tokenMatch: tokenMatches }, 'Webhook verification failed');
      return reply.code(403).send({ error: 'Verification failed' });
    }
  );

  // ==================== POST /webhook — Receive messages ====================
  app.post(
    '/webhook',
    {
      schema: {
        tags: ['Webhook'],
        description: 'Receive incoming WhatsApp messages from Meta',
      },
      // Skip Fastify's built-in Zod validation — we validate manually after HMAC verification
      validatorCompiler: () => {
        return function (data) {
          return { value: data };
        };
      },
      serializerCompiler: () => {
        return function (data) {
          return JSON.stringify(data);
        };
      },
    },
    async (request: FastifyRequest, reply: FastifyReply) => {
      // Always verify the signature; with no app secret nothing can be verified,
      // so everything is refused.
      if (!config.meta.appSecret) {
        logger.error('META_APP_SECRET is not set: refusing webhook');
        return reply.code(500).send({ error: 'Internal error' });
      }
      const signature = request.headers['x-hub-signature-256'] as string | undefined;

      if (!signature) {
        logger.warn('Missing X-Hub-Signature-256 header');
        return reply.code(401).send({ error: 'Missing signature' });
      }

      // Use the raw bytes captured by the custom JSON content type parser in main.ts
      const rawBody = (request as unknown as { rawBody: Buffer }).rawBody;
      if (!rawBody) {
        logger.warn('Missing raw body for signature verification');
        return reply.code(500).send({ error: 'Internal error' });
      }
      const isValid = verifyWebhookSignature(rawBody, signature, config.meta.appSecret);

      if (!isValid) {
        logger.warn('Invalid webhook signature');
        return reply.code(401).send({ error: 'Invalid signature' });
      }

      // Validate top-level webhook structure before processing
      const parseResult = WebhookBodySchema.safeParse(request.body);
      if (!parseResult.success) {
        logger.warn({ errors: parseResult.error.issues }, 'Malformed webhook payload — skipping');
        return reply.code(200).send('EVENT_RECEIVED');
      }
      const body = parseResult.data as WebhookBody;

      // Status updates and receipts carry no messages, so nothing heavy runs for
      // them: they take no slot and can never be refused with a 503.
      const extracted = extractMessages(body);
      if (extracted.length === 0) {
        processWebhookMessages(body).catch((error) => {
          logger.error({ error }, 'Error processing webhook (status update)');
        });
        return reply.code(200).send('EVENT_RECEIVED');
      }

      // A batch holds its slots through downloads, transcription and the AI poll,
      // so it is bounded globally (one slot per batch) and per sender. Reserve
      // before acknowledging: with no slot free, a non-2xx makes Meta retry this
      // batch (a 200 followed by a dropped payload would lose it). A sender at
      // its cap only refuses the batch when no sender in it has room, so a
      // multi-sender payload can never become impossible to accept.
      const senders = [...new Set(extracted.map((item) => getSenderPhone(item.message)))];
      if (!reserveWebhookBatchSlot()) {
        return reply.code(503).send({ error: 'Busy' });
      }
      const reserved: string[] = [];
      for (const sender of senders) {
        if (reserveSenderSlot(sender)) reserved.push(sender);
      }
      if (reserved.length === 0) {
        releaseWebhookBatchSlot();
        return reply.code(503).send({ error: 'Busy' });
      }
      // Fire and forget, inside the reserved slots: many signed webhooks can
      // arrive at once and each one holds downloads and an AI poll open.
      processWebhookMessages(body)
        .catch((error) => {
          logger.error({ error }, 'Error processing webhook messages');
        })
        .finally(() => {
          releaseWebhookBatchSlot();
          for (const sender of reserved) releaseSenderSlot(sender);
        });

      return reply.code(200).send('EVENT_RECEIVED');
    }
  );
}

/**
 * Whitelist gate for an inbound Cloud API message.
 *
 * The webhook carries only the sender's bare phone (`message.from`) and no group
 * context, so the conversation is always private here: both the phone and the
 * equivalent `…@s.whatsapp.net` id are offered to the matcher, which is what
 * lets `+49…`, spaced, and JID-form entries all work. Group JID entries remain
 * inert on Cloud — a documented platform limitation, not a matcher one.
 */
async function passesWhitelist(senderPhone: string): Promise<boolean> {
  // The AI API's effective whitelist (services/live-whitelist.ts); unavailable
  // → drop (fail closed).
  const wl = await getLiveWhitelist();
  if (!wl) return false;
  return isWhitelisted(wl, phoneToJid(senderPhone), `+${senderPhone}`);
}

/**
 * Process incoming webhook messages asynchronously.
 * This runs after the 200 response has been sent to Meta.
 */
interface ParsedLocation {
  latitude: number;
  longitude: number;
  label: string;
}

/**
 * A pin Meta accepts but the AI API cannot use: absent or non-numeric
 * coordinates, or outside the valid ranges. Returns undefined so the caller
 * neither shows a typing indicator nor forwards a location it would drop.
 */
function parseLocation(location: WebhookLocationMessage | undefined): ParsedLocation | undefined {
  if (!location) return undefined;
  const latitude = Number(location.latitude);
  const longitude = Number(location.longitude);
  if (
    !Number.isFinite(latitude) ||
    !Number.isFinite(longitude) ||
    Math.abs(latitude) > 90 ||
    Math.abs(longitude) > 180
  ) {
    return undefined;
  }
  return {
    latitude,
    longitude,
    label: [location.name, location.address].filter(Boolean).join(' — '),
  };
}

async function processWebhookMessages(body: WebhookBody): Promise<void> {
  const extracted = extractMessages(body);

  if (extracted.length === 0) {
    logger.debug('No messages in webhook payload (likely a status update)');
    return;
  }

  for (const { message, contact, metadata } of extracted) {
    const senderPhone = getSenderPhone(message);
    const senderName = getSenderName(contact);
    const messageId = message.id;
    messagesReceived.inc({ type: message.type, conversation_type: 'private' });

    // The app secret is shared by every number on the Meta app; only this bot's
    // own number is ours to answer (otherwise histories and memories mix).
    if (config.meta.phoneNumberId && metadata.phone_number_id !== config.meta.phoneNumberId) {
      logger.warn(
        { messageId, phoneNumberId: metadata.phone_number_id },
        'Webhook message addressed to another phone number; dropping'
      );
      continue;
    }

    // Drop redeliveries before any download or paid transcription.
    if (!isFirstDelivery(messageId)) {
      logger.debug({ messageId }, 'Duplicate webhook message; skipping');
      continue;
    }

    // Parse a location up front so the typing indicator only fires for a pin
    // that will actually be forwarded (an invalid one is silently skipped).
    const location = message.type === 'location' ? parseLocation(message.location) : undefined;

    // Whitelist check: skip non-whitelisted phones
    if (!(await passesWhitelist(senderPhone))) {
      logger.info({ senderPhone }, 'Skipping non-whitelisted phone');
      continue;
    }

    // A whitelisted sender still cannot push unlimited messages per minute; each
    // one pins a download/transcription/AI poll. Excess messages are dropped.
    if (
      !allowUnauthenticatedRequest('cloud-sender', senderPhone, MAX_MESSAGES_PER_SENDER_PER_MINUTE)
    ) {
      logger.warn({ senderPhone }, 'Sender over the per-minute message budget; dropping');
      continue;
    }

    logger.info(
      { type: message.type, from: senderPhone, messageId },
      'Processing incoming message'
    );

    // Fire the typing indicator as early as possible — before any Graph API
    // download or transcription — so the user sees feedback immediately. Meta
    // dismisses it automatically on the first outbound reply or after 25 s.
    // Only types we will actually respond to; reactions/other are skipped.
    if (
      message.type === 'text' ||
      message.type === 'image' ||
      message.type === 'audio' ||
      message.type === 'document' ||
      location !== undefined
    ) {
      await sendTypingIndicator(messageId);
    }

    try {
      switch (message.type) {
        case 'text': {
          const text = getMessageText(message);
          if (text) {
            await handleTextMessage(senderPhone, messageId, text, senderName);
          }
          break;
        }

        case 'image': {
          const mediaId = getMediaId(message);
          if (mediaId) {
            const imageData = await extractImageData(mediaId);
            if (imageData) {
              const caption = message.image?.caption || '';
              const text = caption || 'Image received';
              await handleTextMessage(senderPhone, messageId, text, senderName, imageData);
            } else {
              await sendText(senderPhone, locale.imageProcessFailed);
            }
          }
          break;
        }

        case 'audio': {
          const mediaId = getMediaId(message);
          if (mediaId) {
            const mimetype = message.audio?.mime_type || 'audio/ogg';
            const transcription = await extractAndTranscribeAudio(mediaId, mimetype);
            if (transcription) {
              await handleTextMessage(senderPhone, messageId, transcription, senderName);
            } else {
              logger.warn({ messageId, senderPhone }, 'Audio transcription failed, skipping');
            }
          }
          break;
        }

        case 'document': {
          const mediaId = getMediaId(message);
          if (mediaId) {
            const mimetype = message.document?.mime_type || 'application/pdf';
            const filename = getDocumentFilename(message) || `document_${Date.now()}.pdf`;
            const documentData = await extractDocumentData(mediaId, mimetype, filename);
            const caption = message.document?.caption || '';
            const text = caption || `Document: ${filename}`;

            if (documentData && 'tooLarge' in documentData) {
              logger.info({ messageId }, 'PDF over the chat size cap');
              await sendText(senderPhone, chatPdfTooLargeText());
            } else if (documentData && isChatPdfTooLarge(base64DecodedSize(documentData.data))) {
              logger.info({ messageId }, 'PDF over the chat size cap');
              await sendText(senderPhone, chatPdfTooLargeText());
            } else if (documentData) {
              await handleTextMessage(
                senderPhone,
                messageId,
                text,
                senderName,
                undefined,
                documentData
              );
            } else {
              // Non-PDF or download failure — send user-facing error
              await sendText(senderPhone, locale.pdfOnly);
            }
          }
          break;
        }

        case 'location': {
          // The marker goes to history; the coordinates travel separately so the
          // AI API can attach them to a report without trusting the model.
          if (location) {
            const coords = `${location.latitude.toFixed(5)}, ${location.longitude.toFixed(5)}`;
            const marker = location.label
              ? `[${locale.locationLabel}: ${coords} — ${location.label}]`
              : `[${locale.locationLabel}: ${coords}]`;
            await handleTextMessage(
              senderPhone,
              messageId,
              marker,
              senderName,
              undefined,
              undefined,
              {
                location: { latitude: location.latitude, longitude: location.longitude },
              }
            );
          }
          break;
        }

        case 'reaction': {
          logger.debug(
            { messageId, emoji: message.reaction?.emoji, senderPhone },
            'Received reaction, skipping'
          );
          break;
        }

        default: {
          logger.debug(
            { type: message.type, messageId, senderPhone },
            'Unsupported message type, skipping'
          );
          break;
        }
      }
    } catch (error) {
      logger.error(
        { error, type: message.type, messageId, senderPhone },
        'Error processing individual message'
      );
      try {
        await sendReaction(senderPhone, messageId, '❌');
      } catch (reactionError) {
        logger.error({ error: reactionError }, 'Failed to send failure reaction');
      }
    }
  }
}

// Exported for unit tests only.
export const _internals = { passesWhitelist };
