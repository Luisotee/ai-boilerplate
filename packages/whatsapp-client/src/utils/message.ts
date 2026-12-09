import {
  normalizeMessageContent,
  type GroupParticipant,
  type WAMessage,
  type WAMessageKey,
  type proto,
} from '@whiskeysockets/baileys';
import { extractPhoneFromJid, phoneFromJid, stripDeviceSuffix } from './jid.js';
import { isTypedMention } from './typed-mention.js';
import { logger } from '../logger.js';

/**
 * The display name the sender actually publishes, or undefined.
 *
 * Deliberately has NO identifier fallback: under v7 LID addressing the JID's
 * local part is an anonymized account id, and storing that as someone's profile
 * name renders a bare LID as if it were a person. Use this wherever the value
 * may reach `User.name`; use getSenderName() for message-row labels.
 */
export function getPushName(msg: WAMessage): string | undefined {
  return msg.pushName || msg.verifiedBizName || undefined;
}

/**
 * Get sender name from message.
 *
 * Always returns something — this labels the message row (group bubbles, the
 * content prefix), so a last-resort identifier beats an empty string. Prefers
 * the PN Baileys carries alongside a LID over the LID's meaningless digits.
 */
export function getSenderName(msg: WAMessage): string {
  const altPhone = phoneFromJid(
    stripDeviceSuffix(msg.key.participantAlt || msg.key.remoteJidAlt || '')
  );
  return (
    getPushName(msg) ?? altPhone ?? extractPhoneFromJid(msg.key.participant || msg.key.remoteJid!)
  );
}

/**
 * Extract contextInfo from any message type.
 * contextInfo lives on the specific message type (imageMessage, audioMessage, etc.),
 * not always on extendedTextMessage.
 */
function getContextInfo(msg: WAMessage) {
  const m = msg.message;
  if (!m) return null;

  return (
    m.extendedTextMessage?.contextInfo ??
    m.imageMessage?.contextInfo ??
    m.audioMessage?.contextInfo ??
    m.videoMessage?.contextInfo ??
    m.documentMessage?.contextInfo ??
    m.documentWithCaptionMessage?.message?.documentMessage?.contextInfo ??
    m.viewOnceMessage?.message?.imageMessage?.contextInfo ??
    m.viewOnceMessage?.message?.videoMessage?.contextInfo ??
    null
  );
}

/**
 * The user-visible text of a (normalized) message: its body, or the caption of
 * an image, video or document. Undefined when there is none.
 */
export function getMessageText(message: proto.IMessage | null | undefined): string | undefined {
  if (!message) return undefined;
  return (
    message.conversation ||
    message.extendedTextMessage?.text ||
    message.imageMessage?.caption ||
    message.videoMessage?.caption ||
    message.documentMessage?.caption ||
    undefined
  );
}

/**
 * Whether a (normalized) message carries content the router handles: text,
 * audio, an image or a document. Reactions, stickers, polls and protocol
 * messages (an edit's or revoke's own upsert) don't, so they must not open or
 * consume the mention window.
 */
export function carriesHandledContent(message: proto.IMessage | null | undefined): boolean {
  if (!message) return false;
  return Boolean(
    message.conversation ||
    message.extendedTextMessage?.text ||
    message.audioMessage ||
    message.imageMessage ||
    message.documentMessage ||
    message.locationMessage ||
    message.liveLocationMessage
  );
}

/**
 * Whether a (normalized) group message opens with one of the bot's own
 * commands, which address the bot by itself without an @mention.
 */
export function isSelfAddressingCommand(
  message: proto.IMessage | null | undefined,
  commands: readonly string[]
): boolean {
  if (commands.length === 0) return false;
  const text = message?.conversation || message?.extendedTextMessage?.text;
  if (!text) return false;
  const token = text.trim().split(/\s+/)[0]?.replace(/^\/+/, '').toLowerCase();
  return Boolean(token && commands.includes(token));
}

/**
 * Check if bot is mentioned in group message.
 *
 * A mention pill (`contextInfo.mentionedJid`) is checked in both phone JID
 * (@s.whatsapp.net) and LID (@lid) form. When the message carries NO pill at
 * all, a typed `@Name` also counts (`utils/typed-mention.ts`), matched against
 * `typedNames` (BOT_NAME, the bot's profile name, its phone digits). With any
 * pill present the typed check is skipped, so a pill for a human whose name
 * happens to match the bot's never addresses the bot.
 */
export function isBotMentioned(
  msg: WAMessage,
  botJid: string,
  botLid?: string,
  typedNames: readonly (string | undefined | null)[] = []
): boolean {
  const contextInfo = getContextInfo(msg);
  const mentionedJids = contextInfo?.mentionedJid || [];
  const matchesJid = mentionedJids.includes(botJid);
  const matchesLid = botLid ? mentionedJids.includes(botLid) : false;
  const matchesTyped =
    mentionedJids.length === 0 &&
    typedNames.length > 0 &&
    isTypedMention(getMessageText(normalizeMessageContent(msg.message)) ?? '', typedNames);

  logger.debug(
    { botJid, botLid, mentionedJids, matchesJid, matchesLid, matchesTyped },
    'Checking bot mention'
  );
  return matchesJid || matchesLid || matchesTyped;
}

/**
 * Check if message is a reply to bot
 * Supports both phone JID (@s.whatsapp.net) and LID (@lid) formats
 */
export function isReplyToBotMessage(msg: WAMessage, botJid: string, botLid?: string): boolean {
  const quotedParticipant = getContextInfo(msg)?.participant;
  return quotedParticipant === botJid || (!!botLid && quotedParticipant === botLid);
}

/**
 * Determine if bot should respond in group chat
 * Checks for both @mention (JID or LID) and replies to bot messages
 */
export function shouldRespondInGroup(
  msg: WAMessage,
  botJid: string,
  botLid?: string,
  typedNames: readonly (string | undefined | null)[] = []
): boolean {
  return (
    isBotMentioned(msg, botJid, botLid, typedNames) || isReplyToBotMessage(msg, botJid, botLid)
  );
}

/**
 * Whether the sender of a group message is an admin/superadmin of that group.
 *
 * Matches on every identifier either side carries — the sender's
 * `key.participant` / `key.participantAlt` against each participant's `id`,
 * `lid` and `phoneNumber` — because the sender may be LID-addressed while the
 * group metadata lists the phone JID (or vice versa). The AI API refuses admin
 * commands on anything but an explicit `true`, so a format mismatch would lock
 * a real admin out.
 */
export function isSenderGroupAdmin(
  participants: GroupParticipant[],
  key: Pick<WAMessageKey, 'participant' | 'participantAlt'>
): boolean {
  const senderIds = new Set(
    [key.participant, key.participantAlt]
      .filter((j): j is string => Boolean(j))
      .map(stripDeviceSuffix)
  );
  if (senderIds.size === 0) return false;
  const participant = participants.find((p) =>
    [p.id, p.lid, p.phoneNumber].some((j) => j && senderIds.has(stripDeviceSuffix(j)))
  );
  return participant?.admin === 'admin' || participant?.admin === 'superadmin';
}
