import type { WAMessageKey, WASocket } from '@whiskeysockets/baileys';
import { logger } from '../logger.js';
import { isSenderGroupAdmin } from '../utils/message.js';
import { getGroupMetadataBounded } from './group-cache.js';

/** Longest an admin lookup may hold up a reply; a timeout counts as not-admin. */
export const ADMIN_LOOKUP_TIMEOUT_MS = 3_000;

/**
 * Strips leading `@mention` tokens: what `^(@\S+\s*)+` matched, but in one
 * linear pass. A nested quantifier over `\S+` backtracks exponentially on
 * adversarial input, and group text comes straight from users.
 */
function stripLeadingMentions(text: string): string {
  let rest = text;
  while (rest.startsWith('@')) {
    const ws = rest.search(/\s/);
    if (ws === -1) return rest.length === 1 ? rest : ''; // one mention to the end
    if (ws === 1) return rest; // a bare '@' is not a mention, so nothing strips
    rest = rest.slice(ws).trimStart();
  }
  return rest;
}

/** Mirrors the AI API's `is_command`: a `/` after any leading @mentions. */
export function looksLikeCommand(text: string): boolean {
  return stripLeadingMentions(text).trimStart().startsWith('/');
}

/**
 * A group action's one-time confirmation (`confirm 1234`, the AI API's
 * `confirm.word`; Portuguese `confirmar`). Matched here so the admin status is
 * looked up live: confirming a destructive action must never trust a cached
 * role (a demoted admin would otherwise keep the power for the cache's TTL).
 */
const GROUP_CONFIRMATION_RE = /^\/?(?:confirm|confirmar)\s+\d{4,8}\s*$/i;

export function looksLikeGroupConfirmation(text: string): boolean {
  return GROUP_CONFIRMATION_RE.test(stripLeadingMentions(text.trim()));
}

/**
 * Admin status of the sender of an ADDRESSED group message, for the AI API.
 *
 * The AI API fails closed (anything but `true` is refused) both for admin
 * commands (`/clean`, `/broadcast`, …) and for agent tools that change a
 * group's data or settings ("@bot clear this group's history", "@bot stop the
 * announcements here"), so both need it.
 *
 * - A slash command and a group-action confirmation (`confirm 1234`) get a live
 *   `groupMetadata` fetch, bypassing the cache.
 * - Any other addressed message reads the 5-minute metadata cache. That also
 *   gates `clean_user_data`; `whatsapp.ts` evicts the group on every
 *   `group-participants.update` (promote/demote included) and clears the whole
 *   cache on every (re)connect, so a demotion made while the socket was down
 *   no longer outlives the connection.
 *
 * Both lookups are bounded by `ADMIN_LOOKUP_TIMEOUT_MS` so a slow metadata
 * query can't stall the reply. Returns `undefined` when the lookup fails or
 * times out, which the API treats as "not an admin". Callers must not call
 * this for un-addressed (saved-only) chatter.
 */
export async function resolveSenderGroupAdmin(
  sock: WASocket,
  groupJid: string,
  key: Pick<WAMessageKey, 'participant' | 'participantAlt'>,
  text: string
): Promise<boolean | undefined> {
  try {
    const live = looksLikeCommand(text) || looksLikeGroupConfirmation(text);
    const metadata = live
      ? await withTimeout(sock.groupMetadata(groupJid), ADMIN_LOOKUP_TIMEOUT_MS)
      : await getGroupMetadataBounded(sock, groupJid, ADMIN_LOOKUP_TIMEOUT_MS);
    if (!metadata) {
      logger.warn({ groupJid }, 'Group admin lookup timed out or failed');
      return undefined;
    }
    const isAdmin = isSenderGroupAdmin(metadata.participants, key);
    logger.debug({ groupJid, isAdmin }, 'Checked group admin status');
    return isAdmin;
  } catch (error) {
    logger.warn({ error, groupJid }, 'Failed to check group admin status');
    return undefined;
  }
}

/** Resolve with `undefined` once `ms` passes; the underlying call keeps running. */
async function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T | undefined> {
  let timer: NodeJS.Timeout | undefined;
  const timeout = new Promise<undefined>((resolve) => {
    timer = setTimeout(() => resolve(undefined), ms);
  });
  try {
    return await Promise.race([promise, timeout]);
  } finally {
    clearTimeout(timer);
  }
}
