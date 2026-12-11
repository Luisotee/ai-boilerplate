/**
 * grammY update dispatch — wires bot.on(...) handlers to our internal
 * handlers. Called once from main.ts, before the Fastify server accepts
 * webhook deliveries.
 */
import type { Message } from 'grammy/types';
import { bot, type TelegramContext } from './bot.js';
import { config } from './config.js';
import { handleTextMessage } from './handlers/text.js';
import { editMessage } from './api-client.js';
import { extractAndTranscribeVoice } from './handlers/voice.js';
import { extractPhotoData, type PhotoExtraction } from './handlers/photo.js';
import { collectAlbumItem } from './utils/album-buffer.js';
import { extractDocumentData } from './handlers/document.js';
import { chatPdfTooLargeText } from './utils/chat-pdf.js';
import { locale } from './locale.js';
import { handleSharedContact, offerPhoneLink } from './handlers/link-prompt.js';
import { logger } from './logger.js';
import * as telegramApi from './services/telegram-api.js';
import { chatIdToJid, chatTypeToConversationType } from './utils/telegram-id.js';
import { addressingOf, stripBotMention, type BotIdentity } from './utils/mention.js';
import { createMentionWindow } from './utils/mention-window.js';
import { documentMarker, imageMarker } from './utils/group-media-marker.js';
import { isWhitelisted, type Whitelist } from './utils/whitelist.js';
import { getLiveWhitelist } from './services/live-whitelist.js';
import { decideGroupGating } from './utils/gating.js';
import { isSenderGroupAdmin } from './services/group-admin.js';
import { messagesReceived } from './metrics.js';

// "@bot, then the question": the sender's next group message after a mention
// counts as addressed (utils/mention-window.ts). Keyed `<chat id>|<sender id>`.
const mentionWindow = createMentionWindow(config.mentionWindowMs);

interface AlbumItem {
  ctx: TelegramContext;
  messageId: number;
  caption: string;
  /** Not addressed to the bot (an un-mentioned group photo): history only. */
  saveOnly: boolean;
  /** Started at once for an addressed photo; lazily otherwise. */
  photo?: Promise<PhotoExtraction>;
}

/**
 * One photo of an album. The first one to arrive (the leader) waits for the
 * album to settle, then decides for the whole album: in a group only the
 * captioned photo mentions the bot, so the album is answered when ANY photo is
 * addressed (all photos in one request), and otherwise each photo is saved as
 * a history marker. The others return.
 */
async function handleAlbumPhoto(
  ctx: TelegramContext,
  albumId: string,
  caption: string,
  saveOnly: boolean
): Promise<void> {
  const items = await collectAlbumItem<AlbumItem>(
    `${ctx.chat?.id}:${albumId}`,
    {
      ctx,
      messageId: ctx.msg?.message_id ?? 0,
      caption,
      saveOnly,
      photo: saveOnly ? undefined : extractPhotoData(ctx),
    },
    config.album
  );
  if (!items) return; // another photo of this album leads it

  items.sort((a, b) => a.messageId - b.messageId);
  if (items.every((item) => item.saveOnly)) {
    for (const item of items) {
      await handleTextMessage(item.ctx, imageMarker(item.caption), {
        senderJid: item.ctx.from ? chatIdToJid(item.ctx.from.id) : undefined,
        saveOnly: true,
      });
    }
    return;
  }

  ctx.chatAction = 'typing';
  const results = await Promise.all(items.map((item) => item.photo ?? extractPhotoData(item.ctx)));
  const images = results.flatMap((r) =>
    r.kind === 'ok' ? [{ data: r.data, mimetype: r.mimetype }] : []
  );
  if (images.length < results.length) {
    logger.warn(
      { albumId, received: results.length, downloaded: images.length },
      'Some album photos could not be downloaded'
    );
  }
  if (images.length === 0) {
    await ctx.reply(
      results.some((r) => r.kind === 'too-large')
        ? locale.telegramImageTooLarge
        : locale.imageDownloadFailed
    );
    return;
  }

  const isGroup = chatTypeToConversationType(ctx.chat?.type ?? 'private') === 'group';
  const rawCaption = items.find((item) => item.caption)?.caption ?? '';
  const albumCaption = isGroup ? stripBotMentionFromCtx(ctx, rawCaption) : rawCaption;
  await handleTextMessage(ctx, albumCaption || 'Image received', {
    senderJid: ctx.from ? chatIdToJid(ctx.from.id) : undefined,
    images,
    // Same fail-closed admin rule as text: resolve it for an answered group album.
    isGroupAdmin: isGroup ? await isSenderGroupAdmin(ctx) : undefined,
  });
}

export function registerUpdateHandlers(): void {
  // Count every incoming message once, before any handler decides to skip it.
  bot.use(async (ctx, next) => {
    const message = ctx.message;
    if (message) {
      const type = message.location
        ? 'location'
        : message.contact
          ? 'contact'
          : message.photo
            ? 'image'
            : message.document
              ? 'document'
              : message.voice || message.audio
                ? 'audio'
                : message.text
                  ? 'text'
                  : 'other';
      messagesReceived.inc({
        type,
        conversation_type: chatTypeToConversationType(ctx.chat?.type ?? 'private'),
      });
    }
    await next();
  });

  // ---------------- Account linking (phone share) ----------------
  // Registered FIRST: grammY runs middleware in registration order, and the
  // catch-all `message:text` below would otherwise forward /linkphone to the
  // AI API as ordinary text. `/link` and `/link <code>` still go to the AI API,
  // which owns the code flow.
  bot.command('linkphone', async (ctx) => {
    // saveOnly: an un-addressed or (GROUP_GATING=membership) non-whitelisted
    // group sender gets no reply at all, not even the "private only" hint.
    const { skip, saveOnly } = await resolveGate(ctx);
    if (skip || saveOnly) return;
    await offerPhoneLink(ctx);
  });

  bot.on('message:contact', async (ctx) => {
    // A shared contact is not a question: it must not consume the window.
    if ((await resolveGate(ctx, { mentionWindow: false })).skip) return;
    await handleSharedContact(ctx);
  });

  // ---------------- Location ----------------
  // A shared pin. Live-location MOVES arrive as edited messages, which this
  // filter does not see, so a live share answers once, like a static pin.
  bot.on('message:location', async (ctx) => {
    const { skip, isGroup, saveOnly } = await resolveGate(ctx);
    if (skip) return;

    const { latitude, longitude } = ctx.msg.location;
    if (
      !Number.isFinite(latitude) ||
      !Number.isFinite(longitude) ||
      Math.abs(latitude) > 90 ||
      Math.abs(longitude) > 180
    ) {
      return;
    }
    const coords = `${latitude.toFixed(5)}, ${longitude.toFixed(5)}`;
    const marker = `[${locale.locationLabel}: ${coords}]`;

    await handleTextMessage(ctx, marker, {
      senderJid: ctx.from ? chatIdToJid(ctx.from.id) : undefined,
      saveOnly,
      location: { latitude, longitude },
      isGroupAdmin: isGroup && !saveOnly ? await isSenderGroupAdmin(ctx) : undefined,
    });
  });

  // ---------------- Text ----------------
  bot.on('message:text', async (ctx) => {
    const { skip, isGroup, saveOnly } = await resolveGate(ctx);
    if (skip) return;

    const text = ctx.msg.text;
    // Only strip the mention when answering; a saved-only transcript line
    // should read exactly as it was written in the group.
    const cleanText = isGroup && !saveOnly ? stripBotMentionFromCtx(ctx, text) : text;

    // The AI API gates group admin commands and agent tools that change a
    // group's settings (e.g. "@bot stop the announcements here") and fails
    // closed: anything but an explicit `true` is refused. So resolve admin
    // status for every ADDRESSED group message — the one that is about to cost
    // an AI call anyway. Un-addressed chatter (saved only) never pays for a
    // getChatMember round trip.
    const isGroupAdmin = isGroup && !saveOnly ? await isSenderGroupAdmin(ctx) : undefined;

    await handleTextMessage(ctx, cleanText, {
      senderJid: ctx.from ? chatIdToJid(ctx.from.id) : undefined,
      saveOnly,
      isGroupAdmin,
    });
  });

  // ---------------- Edited text ----------------
  // Keep the saved copy in step with an edit (the AI API re-embeds it). The Bot
  // API delivers no deletions, so there is no revoke here. Silent: no reply,
  // no reaction, and the mention window is neither opened nor consumed.
  // Caption edits are skipped (the row holds an `[Image: …]` marker).
  bot.on('edited_message:text', async (ctx) => {
    const { skip, isGroup } = await resolveGate(ctx, { mentionWindow: false });
    if (skip || !ctx.chat) return;
    // In a group, always strip a leading bot mention (the save path strips it
    // from addressed messages), so the stored form doesn't depend on whether
    // the edit added or removed it. An edit down to just "@bot" keeps the raw
    // text: an empty edit is refused (422) and the old text would stay.
    const text = ctx.editedMessage.text;
    const cleanText = (isGroup && stripBotMentionFromCtx(ctx, text)) || text;
    const changed = await editMessage(
      {
        whatsappJid: chatIdToJid(ctx.chat.id),
        messageId: String(ctx.editedMessage.message_id),
        senderJid: isGroup && ctx.from ? chatIdToJid(ctx.from.id) : undefined,
      },
      cleanText
    );
    logger.info(
      { chatId: ctx.chat.id, messageId: ctx.editedMessage.message_id, changed },
      'Applied message edit'
    );
  });

  // ---------------- Voice / Audio ----------------
  bot.on(['message:voice', 'message:audio'], async (ctx) => {
    const { skip, isGroup, saveOnly } = await resolveGate(ctx);
    if (skip) return;

    if (saveOnly) {
      // For voice we don't save a transcript on non-mention — matches Baileys
      // behavior (no attempt to transcribe group chatter just for context).
      return;
    }

    ctx.chatAction = 'typing';
    const result = await extractAndTranscribeVoice(ctx);

    if (result.kind === 'ok') {
      await handleTextMessage(ctx, result.transcription, {
        senderJid: ctx.from ? chatIdToJid(ctx.from.id) : undefined,
        isGroupAdmin: isGroup ? await isSenderGroupAdmin(ctx) : undefined,
      });
      return;
    }

    if (result.kind === 'no-voice') {
      // Defensive — the filter query above shouldn't deliver these, but bail
      // silently if it does.
      return;
    }

    logger.warn(
      { updateId: ctx.update.update_id, kind: result.kind },
      'Voice handler did not produce a transcription'
    );

    const chatId = ctx.chat?.id;
    const messageId = ctx.msg?.message_id;
    if (chatId !== undefined && messageId !== undefined) {
      try {
        await telegramApi.sendReaction(chatId, messageId, '❌');
      } catch (reactionError) {
        logger.warn({ error: reactionError }, 'Failed to send failure reaction');
      }
    }

    switch (result.kind) {
      case 'too-large':
        await ctx.reply(locale.telegramAudioTooLarge);
        break;
      case 'download-error':
        await ctx.reply(locale.audioDownloadFailed);
        break;
      case 'transcription-failed':
        await ctx.reply(locale.transcriptionFailed);
        break;
    }
  });

  // ---------------- Photo ----------------
  bot.on('message:photo', async (ctx) => {
    const { skip, isGroup, saveOnly } = await resolveGate(ctx);
    if (skip) return;

    const caption = ctx.msg.caption ?? '';

    // An album arrives as one update per photo, and in a group only the
    // captioned one mentions the bot: group it first, then gate the album.
    const albumId = ctx.msg.media_group_id;
    if (albumId) {
      await handleAlbumPhoto(ctx, albumId, caption, saveOnly);
      return;
    }

    // Group non-mention: save an [Image] / [Image: caption] marker to history
    // without downloading the binary. Matches Baileys (whatsapp.ts:226-234) so
    // the AI keeps image context across both clients.
    if (saveOnly) {
      await handleTextMessage(ctx, imageMarker(caption), {
        senderJid: ctx.from ? chatIdToJid(ctx.from.id) : undefined,
        saveOnly: true,
      });
      return;
    }

    ctx.chatAction = 'typing';
    const result = await extractPhotoData(ctx);
    const text = (isGroup ? stripBotMentionFromCtx(ctx, caption) : caption) || 'Image received';

    switch (result.kind) {
      case 'ok':
        await handleTextMessage(ctx, text, {
          senderJid: ctx.from ? chatIdToJid(ctx.from.id) : undefined,
          image: { data: result.data, mimetype: result.mimetype },
          isGroupAdmin: isGroup ? await isSenderGroupAdmin(ctx) : undefined,
        });
        break;
      case 'too-large':
        await ctx.reply(locale.telegramImageTooLarge);
        break;
      case 'download-error':
        await ctx.reply(locale.imageDownloadFailed);
        break;
    }
  });

  // ---------------- Document ----------------
  bot.on('message:document', async (ctx) => {
    const { skip, isGroup, saveOnly } = await resolveGate(ctx);
    if (skip) return;

    const caption = ctx.msg.caption ?? '';
    const filename = ctx.msg.document?.file_name ?? 'document.pdf';

    // Group non-mention: save a [Document: filename] marker without
    // downloading the file. Matches Baileys (whatsapp.ts:262-273).
    if (saveOnly) {
      await handleTextMessage(ctx, documentMarker(filename, caption), {
        senderJid: ctx.from ? chatIdToJid(ctx.from.id) : undefined,
        saveOnly: true,
      });
      return;
    }

    ctx.chatAction = 'typing';
    const result = await extractDocumentData(ctx);
    const text =
      (isGroup ? stripBotMentionFromCtx(ctx, caption) : caption) || `Document: ${filename}`;

    switch (result.kind) {
      case 'ok':
        await handleTextMessage(ctx, text, {
          senderJid: ctx.from ? chatIdToJid(ctx.from.id) : undefined,
          document: { data: result.data, mimetype: result.mimetype, filename: result.filename },
          isGroupAdmin: isGroup ? await isSenderGroupAdmin(ctx) : undefined,
        });
        break;
      case 'wrong-type':
        await ctx.reply(locale.pdfOnly);
        break;
      case 'too-large':
        await ctx.reply(locale.telegramPdfTooLarge);
        break;
      case 'over-chat-limit':
        await ctx.reply(chatPdfTooLargeText());
        break;
      case 'download-error':
        await ctx.reply(locale.fileDownloadFailed);
        break;
    }
  });
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Telegram matches on the `tg:<chat_id>` id only — the Bot API exposes no phone
 * number for a chat, so no phone is passed. Phone-shaped entries in a mixed
 * whitelist live in a separate set the matcher never consults here, so a bare
 * number can never accidentally admit a Telegram chat with the same digits.
 */
function chatListedIn(wl: Whitelist, chatId: number | undefined): boolean {
  if (wl.size === 0) return true;
  if (chatId === undefined) return false;
  return isWhitelisted(wl, chatIdToJid(chatId));
}

interface GateResult {
  /** Drop entirely — not saved, not answered. */
  skip: boolean;
  isGroup: boolean;
  /** Save to history without generating a response. */
  saveOnly: boolean;
}

/**
 * The whitelist gate + save-only decision for one update (utils/gating.ts, the
 * truth table shared with Baileys).
 *
 * `jid` mode (default) is the historical behaviour: the CHAT id must be listed
 * — a private chat's id is its user's id, a group's is the group's — and then
 * every member of a listed group may address the bot.
 *
 * `membership` mode: the Bot API cannot enumerate a group's members, so there
 * is no "has a whitelisted member" check to make — every group the bot is in
 * is in scope and its transcript is saved, but only a whitelisted SENDER
 * (`tg:<from.id>`) gets a reply, unless the group itself is listed. This
 * client's decision is the only gate there is for Telegram groups in that
 * mode: the AI API admits every group JID then.
 */
interface GateOptions {
  /**
   * Use (and arm) the "@bot, then the question" window. True for new messages;
   * false for events that must not open or consume it (edits).
   */
  mentionWindow?: boolean;
}

async function resolveGate(ctx: TelegramContext, options: GateOptions = {}): Promise<GateResult> {
  const conversationType = chatTypeToConversationType(ctx.chat?.type ?? 'private');
  const isGroup = conversationType === 'group';
  // The AI API's effective whitelist (services/live-whitelist.ts). Unavailable
  // → drop the update: the gate fails closed.
  const wl = await getLiveWhitelist();
  if (!wl) {
    logger.debug({ chatId: ctx.chat?.id }, 'Skipping update: whitelist unavailable');
    return { skip: true, isGroup, saveOnly: true };
  }
  const whitelistEnabled = wl.size > 0;
  const chatListed = chatListedIn(wl, ctx.chat?.id);
  const membership = isGroup && config.groupGating === 'membership';
  const senderWhitelisted = membership
    ? ctx.from !== undefined && isWhitelisted(wl, chatIdToJid(ctx.from.id))
    : chatListed;

  const decision = decideGroupGating({
    isGroup,
    whitelistEnabled,
    senderWhitelisted,
    groupExplicit: chatListed,
    groupAllowed: membership ? true : chatListed,
    respondInGroup: isGroup && isAddressed(ctx, options),
  });
  if (decision.skip) {
    logger.debug(
      { chatId: ctx.chat?.id, isGroup, groupGating: config.groupGating },
      'Skipping non-whitelisted chat'
    );
  }
  return { skip: decision.skip, isGroup, saveOnly: decision.saveOnly };
}

// Exported for unit tests only.
export const _internals = { resolveGate };

/**
 * `bot.botInfo` THROWS when the bot has not been initialized (grammY >= 1.4x) —
 * it is not merely undefined — so every read must be guarded by `isInited()`.
 * main.ts awaits `bot.init()` before accepting webhook deliveries, so this
 * should never be false in production; the guard exists so a misordered
 * bootstrap degrades to "does not answer in groups" instead of throwing on
 * every single update.
 */
function botIdentity(): BotIdentity | undefined {
  if (!bot.isInited()) {
    logger.error(
      'bot.botInfo unavailable — bot.init() has not completed. Group @-mentions cannot be detected.'
    );
    return undefined;
  }
  return {
    id: bot.botInfo.id,
    // grammy 1.48 types `username` as optional; a bot always has one, and the
    // mention checks below only match non-empty slices, so '' degrades safely.
    username: bot.botInfo.username ?? '',
    typedNames: [config.botName, bot.botInfo.first_name],
  };
}

/**
 * Whether this group message is for the bot: a mention, a reply to the bot, a
 * command, or (with `options.mentionWindow`, the default) the sender's next
 * message after a mention. Only decides `respondInGroup`; the whitelist gate in
 * `resolveGate` still runs around it, so the window can never admit a sender
 * the gate keeps save-only.
 */
function isAddressed(ctx: TelegramContext, options: GateOptions = {}): boolean {
  const message = ctx.msg as Message | undefined;
  const me = botIdentity();
  if (!message || !me) return false;
  const addressing = addressingOf(message, me);
  // Anonymous admins all share `from` = GroupAnonymousBot, so a window keyed
  // on it would let one admin's mention open it for another: skip it for them.
  if (options.mentionWindow === false || message.sender_chat) return addressing !== null;

  const windowKey = `${ctx.chat?.id}|${ctx.from?.id}`;
  if (addressing === 'mention') {
    mentionWindow.arm(windowKey, Date.now());
    return true;
  }
  if (addressing !== null) return true;
  return ctx.from !== undefined && mentionWindow.consume(windowKey, Date.now());
}

function stripBotMentionFromCtx(ctx: TelegramContext, text: string): string {
  const me = botIdentity();
  if (!me) return text;
  return stripBotMention(text, me);
}
