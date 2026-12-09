import * as graphApi from '../services/graph-api.js';
import {
  sendMessageToAI,
  getUserPreferences,
  textToSpeech,
  LATE_REPLY_NOTICE,
  PollTimeoutError,
  type JobMedia,
} from '../api-client.js';
import { sendReplyMedia } from '../utils/reply-media.js';
import { config } from '../config.js';
import { locale } from '../locale.js';
import { messagesSent } from '../metrics.js';
import { Sentry } from '../instrument.js';
import { phoneToJid, isGroupChat, phoneFromJid } from '../utils/jid.js';
import { logger } from '../logger.js';
import { splitResponseIntoBursts, stripSplitDelimiters, sleep } from '../utils/message-split.js';

interface ImageData {
  data: string; // base64 encoded
  mimetype: string;
}

interface DocumentData {
  data: string; // base64 encoded
  mimetype: string;
  filename: string;
}

interface HandleOptions {
  conversationType?: 'private' | 'group';
  senderJid?: string;
  senderName?: string;
  messageId?: string;
  isGroupAdmin?: boolean;
  saveOnly?: boolean;
  /** A shared location pin, sent separately from the history marker text. */
  location?: { latitude: number; longitude: number };
}

/**
 * Handle incoming text messages (with optional image or document).
 * Adapted from the Baileys handler but uses Graph API for sending.
 *
 * @param to - Phone number of the sender (Cloud API format, e.g. "16505551234")
 * @param messageId - Cloud API message ID (wamid...)
 * @param text - Message text content
 * @param senderName - Display name of the sender
 * @param image - Optional base64-encoded image data
 * @param document - Optional base64-encoded document data
 * @param options - Additional message options
 */
export async function handleTextMessage(
  to: string,
  messageId: string,
  text: string,
  senderName: string,
  image?: ImageData,
  document?: DocumentData,
  options?: HandleOptions
): Promise<void> {
  const whatsappJid = phoneToJid(to);
  const phone = phoneFromJid(whatsappJid);
  const conversationType =
    options?.conversationType || (isGroupChat(whatsappJid) ? 'group' : 'private');
  const saveOnly = options?.saveOnly ?? false;

  // Save-only mode: persist message to history without generating a response
  if (saveOnly) {
    logger.debug({ whatsappJid, textLength: text.length }, 'Saving group message to history');
    try {
      await sendMessageToAI(whatsappJid, text, {
        conversationType,
        senderJid: options?.senderJid,
        senderName,
        messageId,
        saveOnly: true,
        phone: phone ?? undefined,
      });
    } catch (error) {
      logger.warn({ error, whatsappJid }, 'Failed to save group message to history');
    }
    return;
  }

  logger.info(
    {
      from: whatsappJid,
      textLength: text.length,
      conversationType,
      hasImage: !!image,
      hasDocument: !!document,
    },
    'Received message'
  );

  try {
    // Typing indicator is fired from the webhook router before dispatch so
    // media messages get immediate feedback during download/transcription.
    let replyMedia: { jobId: string; media: JobMedia[] } | undefined;
    const response = await sendMessageToAI(whatsappJid, text, {
      onMedia: (jobId, media) => {
        replyMedia = { jobId, media };
      },
      conversationType,
      senderJid: options?.senderJid,
      senderName,
      messageId,
      isGroupAdmin: options?.isGroupAdmin,
      phone: phone ?? undefined,
      location: options?.location,
      image,
      document,
    });

    if (response === null) return; // blocked by the API whitelist
    if (!response && !replyMedia) return; // saveOnly mode or empty response

    // Cloud API typing indicator only attaches to the inbound message ID and is
    // consumed on the first outbound send, so we do not re-trigger it between chunks.
    // An images-only reply has no text: send no empty message.
    const chunks = !response.trim()
      ? []
      : splitResponseIntoBursts(response, {
          disabled: !config.messageSplit.enabled || conversationType === 'group',
          maxChunks: config.messageSplit.maxChunks,
        });

    let sentCount = 0;
    try {
      for (let i = 0; i < chunks.length; i++) {
        if (i > 0) {
          const delay = Math.min(
            config.messageSplit.maxDelayMs,
            config.messageSplit.baseDelayMs + chunks[i].length * config.messageSplit.perCharMs
          );
          await sleep(delay);
        }
        await graphApi.sendText(to, chunks[i]);
        messagesSent.inc({ type: 'text' });
        sentCount++;
      }
    } catch (burstErr) {
      if (sentCount === 0) throw burstErr;
      // Partial delivery preferred over an error reaction: user already has content.
      logger.warn(
        { error: burstErr, whatsappJid, sentCount, totalChunks: chunks.length },
        'Burst send failed mid-stream; partial response delivered'
      );
      Sentry.captureException(burstErr);
    }
    const partial = sentCount < chunks.length;
    logger[partial ? 'warn' : 'info'](
      { to: whatsappJid, responseLength: response.length, chunkCount: chunks.length, sentCount },
      partial ? 'Partially sent AI response' : 'Sent AI response'
    );

    // A truncated answer reads as a complete one — tell the user it stopped.
    if (partial) {
      // Separate trys: a chat that rejects the ❌ reaction must still get the
      // notice, so a truncated answer never silently reads as a complete one.
      try {
        await graphApi.sendReaction(to, messageId, '❌');
      } catch (reactionError) {
        logger.warn({ error: reactionError, to }, 'Failed to send failure reaction');
      }
      try {
        await graphApi.sendText(to, locale.partialDelivery);
      } catch (noticeError) {
        logger.warn({ error: noticeError, to }, 'Failed to send partial-delivery notice');
      }
    }

    // --- Response delivered; failures below should NOT trigger error reaction ---

    // Check if TTS is enabled and send voice message
    try {
      // No voice note for an images-only reply (there is no text to read).
      const prefs = !partial && response.trim() ? await getUserPreferences(whatsappJid) : null;
      if (prefs?.tts_enabled) {
        logger.info({ whatsappJid }, 'TTS enabled, generating voice message');
        const audioBuffer = await textToSpeech(stripSplitDelimiters(response), whatsappJid);
        if (audioBuffer) {
          await graphApi.sendAudio(to, audioBuffer, 'audio/ogg; codecs=opus');
          messagesSent.inc({ type: 'audio' });
          logger.info({ whatsappJid }, 'Voice message sent');
        } else {
          logger.warn({ whatsappJid }, 'TTS failed, text-only sent');
        }
      }
    } catch (ttsError) {
      logger.warn({ error: ttsError, whatsappJid }, 'TTS delivery failed, text-only sent');
    }

    // Images last, uploaded as bytes (never by `link`: Meta reports a failed
    // fetch only later by webhook, so the text fallback could not run). Never throws.
    if (replyMedia) {
      await sendReplyMedia(replyMedia.jobId, replyMedia.media, {
        image: async (buffer, item) => {
          await graphApi.sendImage(to, buffer, item.mimetype, item.caption || undefined);
          messagesSent.inc({ type: 'image' });
        },
        text: (fallback) => graphApi.sendText(to, fallback),
      });
    }
  } catch (error) {
    if (error instanceof PollTimeoutError) {
      // The AI API pushes the reply when it is ready: no ❌, just a notice.
      logger.warn({ to, messageId }, 'Reply not ready within the polling window');
      try {
        await graphApi.sendText(to, LATE_REPLY_NOTICE);
      } catch (noticeError) {
        logger.warn({ error: noticeError, to }, 'Failed to send the late-reply notice');
      }
      return;
    }
    logger.error({ error, to, messageId }, 'Error handling text message');
    Sentry.captureException(error);
    try {
      await graphApi.sendReaction(to, messageId, '\u274c');
    } catch (reactionError) {
      logger.error({ error: reactionError }, 'Failed to send failure reaction');
    }
  }
}
