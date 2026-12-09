import type { WASocket, WAMessage } from '@whiskeysockets/baileys';
import { logger } from '../logger.js';
import {
  getUserPreferences,
  LATE_REPLY_NOTICE,
  PollTimeoutError,
  sendMessageToAI,
  textToSpeech,
  type JobMedia,
} from '../api-client.js';
import { sendReplyMedia } from '../utils/reply-media.js';
import { config } from '../config.js';
import { locale } from '../locale.js';
import { messagesSent } from '../metrics.js';
import { Sentry } from '../instrument.js';
import { stripDeviceSuffix, isGroupChat, resolveParticipantJid } from '../utils/jid.js';
import { getPushName, getSenderName } from '../utils/message.js';
import { getGroupSubject } from '../services/group-cache.js';
import { sendFailureReaction } from '../utils/reactions.js';
import {
  getLiveSocket,
  sendSerialized,
  SendTimeoutError,
  WhatsAppNotReadyError,
} from '../services/baileys.js';
import { splitResponseIntoBursts, stripSplitDelimiters, sleep } from '../utils/message-split.js';

interface ImageData {
  buffer: Buffer;
  mimetype: string;
}

interface DocumentData {
  buffer: Buffer;
  mimetype: string;
  filename: string;
}

interface HandleOptions {
  /** When true, saves message to history without generating a response */
  saveOnly?: boolean;
  /** Whether the sender is a group admin (for admin-only commands) */
  isGroupAdmin?: boolean;
  /** E.164 phone number extracted from JID */
  phone?: string;
  /** WhatsApp LID if the message arrived from a LID */
  whatsappLid?: string;
  /** A shared location pin, sent separately from the history marker text. */
  location?: { latitude: number; longitude: number };
}

/**
 * Handle incoming text messages (with optional image or document)
 */
export async function handleTextMessage(
  sock: WASocket,
  msg: WAMessage,
  text: string,
  image?: ImageData,
  document?: DocumentData,
  options?: HandleOptions
): Promise<void> {
  const whatsappJid = stripDeviceSuffix(msg.key.remoteJid!);
  const conversationType = isGroupChat(whatsappJid) ? 'group' : 'private';
  const saveOnly = options?.saveOnly ?? false;
  // The name of the *conversation*: the contact's own pushName in a private
  // chat, the group's subject in a group. Never a participant's name — in a
  // group that would rename the whole conversation after whoever spoke last.
  const profileName =
    conversationType === 'group' ? await getGroupSubject(sock, whatsappJid) : getPushName(msg);
  const isGroupAdmin = options?.isGroupAdmin;
  const phone = options?.phone;
  const whatsappLid = options?.whatsappLid;
  // Group participant as a phone JID, so the same human is recorded under one
  // stable identity regardless of LID-vs-PN addressing. Private chats have no
  // participant.
  const senderJid =
    conversationType === 'group'
      ? await resolveParticipantJid(sock, msg.key.participant, msg.key.participantAlt)
      : undefined;

  // Save-only mode: persist message to history without generating a response
  if (saveOnly) {
    logger.debug({ whatsappJid, textLength: text.length }, 'Saving group message to history');
    try {
      await sendMessageToAI(whatsappJid, text, {
        conversationType,
        senderJid,
        senderName: getSenderName(msg),
        profileName,
        messageId: msg.key.id ?? undefined,
        saveOnly: true,
        phone,
        whatsappLid,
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

  // Presence updates go to the socket that is live now: this handler can run
  // for minutes (AI polling), and a reconnect leaves `sock` dead.
  const liveSocket = () => getLiveSocket() ?? sock;

  // Presence is cosmetic: a failure (e.g. a socket not open yet mid-reconnect)
  // must never abort the reply or trigger the error path.
  const setPresence = (state: 'composing' | 'recording' | 'paused') =>
    liveSocket()
      .sendPresenceUpdate(state, whatsappJid)
      .catch((err: unknown) => logger.debug({ err, whatsappJid, state }, 'Presence update failed'));

  // Send typing indicator
  await setPresence('composing');

  try {
    let replyMedia: { jobId: string; media: JobMedia[] } | undefined;
    const response = await sendMessageToAI(whatsappJid, text, {
      onMedia: (jobId, media) => {
        replyMedia = { jobId, media };
      },
      conversationType,
      senderJid,
      senderName: getSenderName(msg),
      profileName,
      messageId: msg.key.id ?? undefined,
      isGroupAdmin,
      phone,
      whatsappLid,
      location: options?.location,
      image: image
        ? {
            data: image.buffer.toString('base64'),
            mimetype: image.mimetype,
          }
        : undefined,
      document: document
        ? {
            data: document.buffer.toString('base64'),
            mimetype: document.mimetype,
            filename: document.filename,
          }
        : undefined,
    });

    if (response === null) return; // Silently blocked by API whitelist

    // An images-only reply has no text: send no empty message.
    const chunks =
      replyMedia && !response.trim()
        ? []
        : splitResponseIntoBursts(response, {
            disabled: !config.messageSplit.enabled || conversationType === 'group',
            maxChunks: config.messageSplit.maxChunks,
          });

    let sentCount = 0;
    try {
      for (let i = 0; i < chunks.length; i++) {
        if (i > 0) {
          try {
            await liveSocket().sendPresenceUpdate('composing', whatsappJid);
          } catch (presenceErr) {
            logger.warn(
              { error: presenceErr, whatsappJid },
              'Failed to refresh composing presence between chunks'
            );
          }
          const delay = Math.min(
            config.messageSplit.maxDelayMs,
            config.messageSplit.baseDelayMs + chunks[i].length * config.messageSplit.perCharMs
          );
          await sleep(delay);
        }
        await sendSerialized(whatsappJid, { text: chunks[i] });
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
        await sendFailureReaction(msg);
      } catch (reactionError) {
        logger.warn({ error: reactionError, whatsappJid }, 'Failed to send failure reaction');
      }
      try {
        await sendSerialized(whatsappJid, { text: locale.partialDelivery });
      } catch (noticeError) {
        logger.warn({ error: noticeError, whatsappJid }, 'Failed to send partial-delivery notice');
      }
    }

    // --- Text delivered; a TTS failure must not skip the images or send ❌ ---
    try {
      if (!partial && response.trim()) {
        const prefs = await getUserPreferences(whatsappJid);
        if (prefs?.tts_enabled) {
          logger.info({ whatsappJid }, 'TTS enabled, generating voice message');
          await setPresence('recording');
          const audioBuffer = await textToSpeech(stripSplitDelimiters(response), whatsappJid);
          if (audioBuffer) {
            await sendSerialized(whatsappJid, {
              audio: audioBuffer,
              mimetype: 'audio/ogg; codecs=opus',
              ptt: true, // Voice note
            });
            messagesSent.inc({ type: 'audio' });
            logger.info({ whatsappJid }, 'Voice message sent');
          } else {
            logger.warn({ whatsappJid }, 'TTS failed, text-only sent');
          }
        }
      }
    } catch (ttsError) {
      logger.warn({ error: ttsError, whatsappJid }, 'TTS delivery failed, text-only sent');
    }

    // Images last, through the per-chat send queue. Never throws.
    if (replyMedia) {
      await sendReplyMedia(replyMedia.jobId, replyMedia.media, {
        image: async (buffer, item) => {
          await sendSerialized(whatsappJid, {
            image: buffer,
            mimetype: item.mimetype,
            caption: item.caption || undefined,
          });
          messagesSent.inc({ type: 'image' });
        },
        text: (fallback) => sendSerialized(whatsappJid, { text: fallback }),
      });
    }
  } catch (error) {
    if (error instanceof PollTimeoutError) {
      // The AI API pushes the reply when it is ready: no ❌, no error text.
      logger.warn({ whatsappJid }, 'Reply not ready within the polling window');
      try {
        await sendSerialized(whatsappJid, { text: LATE_REPLY_NOTICE });
      } catch (noticeError) {
        logger.warn({ error: noticeError, whatsappJid }, 'Failed to send the late-reply notice');
      }
      return;
    }
    logger.error({ error, whatsappJid }, 'Error processing message');
    Sentry.captureException(error);
    // Link down: a ❌ and an error reply would only wait out another ready
    // window each and fail too.
    if (error instanceof WhatsAppNotReadyError) return;
    await sendFailureReaction(msg);
    // A reply send hung past SEND_TIMEOUT_MS. The queue has moved on, so the ❌
    // (one guarded send) tells the user something went wrong, but no error text:
    // the timed-out send may still land late and the text would contradict it.
    if (error instanceof SendTimeoutError) return;
    try {
      await sendSerialized(whatsappJid, { text: config.errorReplyText });
    } catch (replyErr) {
      logger.warn({ error: replyErr, whatsappJid }, 'Failed to send the error reply');
    }
  } finally {
    await setPresence('paused');
  }
}
