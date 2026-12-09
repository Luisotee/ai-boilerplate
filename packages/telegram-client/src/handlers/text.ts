import { InputFile } from 'grammy';
import type { TelegramContext } from '../bot.js';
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
import { Sentry } from '../instrument.js';
import { messagesSent } from '../metrics.js';
import { locale } from '../locale.js';
import { logger } from '../logger.js';
import { sleep, splitResponseIntoBursts, stripSplitDelimiters } from '../utils/message-split.js';
import { chatIdToJid, chatTypeToConversationType } from '../utils/telegram-id.js';
import * as telegramApi from '../services/telegram-api.js';
import { isParseEntitiesError } from '../services/telegram-api.js';
import { waMarkupToHtml } from '../utils/wa-markup-to-html.js';

interface ImageData {
  data: string;
  mimetype: string;
}

interface DocumentData {
  data: string;
  mimetype: string;
  filename: string;
}

interface HandleOptions {
  senderJid?: string;
  senderName?: string;
  isGroupAdmin?: boolean;
  saveOnly?: boolean;
  image?: ImageData;
  /** Album photos, sent in one request (utils/album-buffer.ts). */
  images?: ImageData[];
  document?: DocumentData;
  /** A shared location pin, sent separately from the history marker text. */
  location?: { latitude: number; longitude: number };
}

/**
 * Reply with WhatsApp markup rendered as Telegram HTML, falling back to plain
 * text if Telegram rejects the entities.
 *
 * Same contract as `telegramApi.sendText`, but via `ctx.reply` so the burst
 * delivery keeps its reply-threading. Chunks arriving here are already
 * length-bounded by `splitResponseIntoBursts` (on the RAW text).
 */
async function replyWithHtmlFallback(
  ctx: TelegramContext,
  text: string,
  options: Parameters<TelegramContext['reply']>[1]
): Promise<void> {
  try {
    await ctx.reply(waMarkupToHtml(text), { ...options, parse_mode: 'HTML' });
  } catch (error) {
    if (!isParseEntitiesError(error)) throw error;
    logger.warn({ error }, 'HTML entities rejected — resending chunk as plain text');
    await ctx.reply(text, options);
  }
}

/**
 * Funnel every inbound handler into this orchestrator. It owns:
 *  - enqueue to the AI API (or save-only for group non-mentions)
 *  - multi-burst response delivery with per-chunk delays
 *  - TTS → voice-note reply when the user has it enabled
 *  - failure reaction on unexpected errors
 */
export async function handleTextMessage(
  ctx: TelegramContext,
  text: string,
  options: HandleOptions = {}
): Promise<void> {
  const chatId = ctx.chat?.id;
  const messageId = ctx.msg?.message_id;
  if (chatId === undefined || messageId === undefined) {
    logger.warn({ update: ctx.update.update_id }, 'Missing chat or message context');
    return;
  }

  const jid = chatIdToJid(chatId);
  const chatType = ctx.chat?.type ?? 'private';
  const conversationType = chatTypeToConversationType(chatType);
  const senderName =
    options.senderName ??
    (ctx.from
      ? `${ctx.from.first_name ?? ''} ${ctx.from.last_name ?? ''}`.trim() ||
        ctx.from.username ||
        'Unknown'
      : 'Unknown');
  // The group's title names the conversation (and is how the shared-group
  // tools find it by name). A private chat is named from sender_name upstream.
  const profileName =
    conversationType === 'group' ? (ctx.chat as { title?: string })?.title || undefined : undefined;

  if (options.saveOnly) {
    logger.debug({ jid, textLength: text.length }, 'Saving group message to history');
    try {
      await sendMessageToAI(jid, text, {
        conversationType,
        senderJid: options.senderJid,
        senderName,
        profileName,
        messageId: String(messageId),
        saveOnly: true,
      });
    } catch (error) {
      logger.warn({ error, jid }, 'Failed to save group message to history');
    }
    return;
  }

  // Keep the "typing…" indicator alive for the full duration of this handler.
  // @grammyjs/auto-chat-action refreshes every ~5s until we return.
  ctx.chatAction = 'typing';

  logger.info(
    {
      from: jid,
      textLength: text.length,
      conversationType,
      hasImage: !!options.image || !!options.images?.length,
      hasDocument: !!options.document,
    },
    'Received message'
  );

  try {
    let replyMedia: { jobId: string; media: JobMedia[] } | undefined;
    const response = await sendMessageToAI(jid, text, {
      onMedia: (jobId, media) => {
        replyMedia = { jobId, media };
      },
      conversationType,
      senderJid: options.senderJid,
      senderName,
      profileName,
      messageId: String(messageId),
      isGroupAdmin: options.isGroupAdmin,
      image: options.image,
      images: options.images,
      document: options.document,
      location: options.location,
      // A bot may delete INCOMING messages only in private chats.
      onContainsCredentials: conversationType === 'private' ? () => ctx.deleteMessage() : undefined,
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
          const delay = Math.min(
            config.messageSplit.maxDelayMs,
            config.messageSplit.baseDelayMs + chunks[i].length * config.messageSplit.perCharMs
          );
          await sleep(delay);
        }
        await replyWithHtmlFallback(ctx, chunks[i], {
          reply_parameters:
            i === 0 ? { message_id: messageId, allow_sending_without_reply: true } : undefined,
        });
        messagesSent.inc({ type: 'text' });
        sentCount++;
      }
    } catch (burstErr) {
      if (sentCount === 0) throw burstErr;
      logger.warn(
        { error: burstErr, jid, sentCount, totalChunks: chunks.length },
        'Burst send failed mid-stream; partial response delivered'
      );
      Sentry.captureException(burstErr);
    }

    const partial = sentCount < chunks.length;
    logger[partial ? 'warn' : 'info'](
      { jid, responseLength: response.length, chunkCount: chunks.length, sentCount },
      partial ? 'Partially sent AI response' : 'Sent AI response'
    );

    // A truncated answer reads as a complete one — tell the user it stopped.
    if (partial) {
      // Separate trys: a chat that rejects the ❌ reaction must still get the
      // notice, so a truncated answer never silently reads as a complete one.
      try {
        await telegramApi.sendReaction(chatId, messageId, '❌');
      } catch (reactionError) {
        logger.warn({ error: reactionError, jid }, 'Failed to send failure reaction');
      }
      try {
        await ctx.reply(locale.partialDelivery);
      } catch (noticeError) {
        logger.warn({ error: noticeError, jid }, 'Failed to send partial-delivery notice');
      }
    }

    // --- Text delivered; failures below must NOT trigger the failure reaction ---

    try {
      // No voice note for an images-only reply (there is no text to read).
      const prefs =
        partial || (replyMedia && !response.trim()) ? null : await getUserPreferences(jid);
      if (prefs?.tts_enabled) {
        logger.info({ jid }, 'TTS enabled, generating voice message');
        const audioBuffer = await textToSpeech(stripSplitDelimiters(response), jid);
        if (audioBuffer) {
          await ctx.replyWithVoice(new InputFile(audioBuffer, 'reply.ogg'));
          messagesSent.inc({ type: 'audio' });
          logger.info({ jid }, 'Voice message sent');
        } else {
          logger.warn({ jid }, 'TTS failed, text-only sent');
        }
      }
    } catch (ttsError) {
      logger.warn({ error: ttsError, jid }, 'TTS delivery failed, text-only sent');
    }

    // Images last (sendPhoto with the bytes; captions max 1024 chars). Never throws.
    // With no text sent (images-only reply), the first image quotes the
    // triggering message, as the first text chunk would have.
    if (replyMedia) {
      let quote: number | undefined = sentCount === 0 ? messageId : undefined;
      await sendReplyMedia(replyMedia.jobId, replyMedia.media, {
        image: async (buffer, item) => {
          await telegramApi.sendImage(
            chatId,
            buffer,
            item.mimetype === 'image/png' ? 'image.png' : 'image.jpg',
            item.caption || undefined,
            quote
          );
          messagesSent.inc({ type: 'image' });
          quote = undefined;
        },
        text: async (fallback) => {
          await telegramApi.sendText(chatId, fallback, quote);
          quote = undefined;
        },
      });
    }
  } catch (error) {
    if (error instanceof PollTimeoutError) {
      // The AI API pushes the reply when it is ready: no reaction, just a notice.
      logger.warn({ jid, messageId }, 'Reply not ready within the polling window');
      try {
        await ctx.reply(LATE_REPLY_NOTICE);
      } catch (noticeError) {
        logger.warn({ error: noticeError, jid }, 'Failed to send the late-reply notice');
      }
      return;
    }
    logger.error({ error, jid, messageId }, 'Error handling text message');
    Sentry.captureException(error);
    try {
      await telegramApi.sendReaction(chatId, messageId, '❌');
    } catch (reactionError) {
      logger.warn({ error: reactionError, jid }, 'Failed to send failure reaction');
    }
    try {
      await ctx.reply(locale.errorReply);
    } catch (replyError) {
      logger.warn({ error: replyError, jid }, 'Failed to send error reply');
    }
  }
}
