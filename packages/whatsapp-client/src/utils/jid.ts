import type { AuthenticationCreds, WASocket } from '@whiskeysockets/baileys';
import { logger } from '../logger.js';
import { getBaileysSocket } from '../services/baileys.js';

/**
 * Strip device suffix from JID
 * Example: "5491126726818:50@s.whatsapp.net" -> "5491126726818@s.whatsapp.net"
 */
export function stripDeviceSuffix(jid: string): string {
  return jid.replace(/:\d+@/, '@');
}

/**
 * Check if JID is a group chat
 */
export function isGroupChat(jid: string): boolean {
  return jid.endsWith('@g.us');
}

/**
 * Extract phone number from JID
 */
export function extractPhoneFromJid(jid: string): string {
  return jid.split('@')[0];
}

/**
 * Extract E.164 phone number from a phone-based JID.
 * Returns null for LIDs and group JIDs.
 * Example: "5491126726818@s.whatsapp.net" -> "+5491126726818"
 */
export function phoneFromJid(jid: string): string | null {
  if (jid.endsWith('@s.whatsapp.net')) {
    return `+${jid.split('@')[0]}`;
  }
  return null;
}

/**
 * Check if JID is a LID (anonymized WhatsApp identifier)
 */
export function isLid(jid: string): boolean {
  return jid.endsWith('@lid');
}

/**
 * Extract paired phone number digits (E.164 without '+') from Baileys auth creds.
 * Checks creds.me.phoneNumber first, then extracts from creds.me.id.
 * Both fields carry JIDs (e.g. "5561999999999:12@s.whatsapp.net"), so both run
 * through stripDeviceSuffix and phoneFromJid, accepting only @s.whatsapp.net
 * JIDs and rejecting LIDs, hosted JIDs (@hosted, @hosted.lid), or group JIDs.
 */
export function extractPairedNumberFromCreds(
  creds?: Pick<AuthenticationCreds, 'me'> | null
): string | null {
  if (!creds?.me) {
    return null;
  }
  for (const raw of [creds.me.phoneNumber, creds.me.id]) {
    if (raw) {
      const phone = phoneFromJid(stripDeviceSuffix(raw));
      if (phone) {
        const digits = phone.replace(/\D/g, '');
        if (digits) return digits;
      }
    }
  }
  return null;
}

/**
 * Resolve the real phone behind a LID via Baileys' LID↔PN mapping store.
 *
 * `getPNForLID` hands back a *device-suffixed* JID (`5511…:0@s.whatsapp.net`),
 * and `@hosted` for hosted LIDs — so the result must go through
 * stripDeviceSuffix before phoneFromJid. Skipping that does NOT fail safe:
 * phoneFromJid only checks the `@s.whatsapp.net` suffix and splits on "@", so
 * it would return "+5511999999999:0" and that gets persisted as the phone.
 *
 * Never throws: a mapping miss must not stop a message from being handled.
 * Every no-phone outcome is logged, because they need different responses — a
 * missing store is a permanent misconfiguration, a cold mapping is transient,
 * and a hosted LID will never resolve at all.
 */
/**
 * A rotating sender can miss the LID↔PN mapping on every message, which must
 * not become one warn line per message (a spam wave would fill the disk and
 * hide real errors). Each issue is logged at most once per LID per window.
 */
const LID_LOG_TTL_MS = 5 * 60_000;
const MAX_LID_LOG_ENTRIES = 2_000;
const lidLoggedAt = new Map<string, number>();

function shouldLogLidIssue(key: string): boolean {
  const now = Date.now();
  if (lidLoggedAt.size >= MAX_LID_LOG_ENTRIES) {
    for (const [tracked, at] of lidLoggedAt) {
      if (now - at >= LID_LOG_TTL_MS) lidLoggedAt.delete(tracked);
    }
    if (lidLoggedAt.size >= MAX_LID_LOG_ENTRIES) lidLoggedAt.clear();
  }
  const at = lidLoggedAt.get(key);
  if (at !== undefined && now - at < LID_LOG_TTL_MS) return false;
  lidLoggedAt.set(key, now);
  return true;
}

export async function resolveLidToPhone(sock: WASocket, lidJid: string): Promise<string | null> {
  if (!isLid(lidJid)) return null;

  const mapping = sock.signalRepository?.lidMapping;
  if (!mapping?.getPNForLID) {
    // Structural, not transient: no LID in this process will ever resolve.
    if (shouldLogLidIssue('no-store')) {
      logger.error({ lidJid }, 'Baileys LID↔PN mapping store unavailable; no phone can resolve');
    }
    return null;
  }

  try {
    const pnJid = await mapping.getPNForLID(lidJid);
    if (!pnJid) {
      if (shouldLogLidIssue(lidJid)) {
        logger.warn({ lidJid }, 'No PN mapping for LID yet; continuing without phone');
      }
      return null;
    }
    const phone = phoneFromJid(stripDeviceSuffix(pnJid));
    if (!phone && shouldLogLidIssue(lidJid)) {
      logger.warn({ lidJid, pnJid }, 'LID mapped to a non-phone JID (hosted LID?); no phone');
    }
    return phone;
  } catch (error) {
    if (shouldLogLidIssue(lidJid)) {
      logger.warn({ error, lidJid }, 'LID→PN lookup failed; continuing without phone');
    }
    return null;
  }
}

/**
 * Resolve the E.164 phone for an incoming message's chat.
 *
 * Under Baileys v7 a chat is LID-addressed by default, so `remoteJid` is often
 * an `@lid` whose digits are an anonymized account id, NOT a phone. Sources, in
 * cost order:
 *   1. phone-based JID (`@s.whatsapp.net`) → its number directly
 *   2. the PN Baileys already carries on `key.remoteJidAlt` — free
 *   3. the LID↔PN mapping store — an in-process LRU, then a local keystore
 *      read. No network: the USync fallback exists only in the PN→LID
 *      direction, so a miss here just returns null.
 *
 * Returns undefined when the phone simply isn't knowable yet.
 *
 * Convention in this module: JID-parsing helpers return `null` ("no such
 * thing"), while helpers feeding an API payload return `undefined` ("field
 * simply absent"). `?? undefined` is the boundary between the two.
 */
export async function resolveSenderPhone(
  sock: WASocket,
  remoteJid: string,
  remoteJidAlt: string | null | undefined
): Promise<string | undefined> {
  const jid = stripDeviceSuffix(remoteJid);

  const direct = phoneFromJid(jid);
  if (direct) return direct;
  if (!isLid(jid)) return undefined;

  const alt = remoteJidAlt ? phoneFromJid(stripDeviceSuffix(remoteJidAlt)) : null;
  return alt ?? (await resolveLidToPhone(sock, jid)) ?? undefined;
}

/**
 * Resolve a group participant's identity as a PHONE JID (`<digits>@s.whatsapp.net`)
 * for the `sender_jid` wire field.
 *
 * Under Baileys v7 a group participant is usually LID-addressed
 * (`key.participant` = `…@lid`), so sending it raw would store an anonymized id
 * that changes with addressing mode and never lines up with the same human's
 * phone-keyed rows. Reuses {@link resolveSenderPhone}'s cost-ordered chain
 * (direct PN → `key.participantAlt` → LID↔PN mapping store), then falls back to
 * the device-stripped raw participant when no phone is knowable yet — a LID is
 * still better than dropping the sender entirely. Returns undefined when the
 * message has no participant (private chats).
 */
export async function resolveParticipantJid(
  sock: WASocket,
  participant: string | null | undefined,
  participantAlt: string | null | undefined
): Promise<string | undefined> {
  if (!participant) return undefined;
  const phone = await resolveSenderPhone(sock, participant, participantAlt);
  return phone ? `${phone.slice(1)}@s.whatsapp.net` : stripDeviceSuffix(participant);
}

/**
 * Check if string is already a JID
 * JIDs contain @ symbol (e.g., 1234567890@s.whatsapp.net, 123456-789@g.us)
 */
export function isJid(identifier: string): boolean {
  return identifier.includes('@');
}

/**
 * Normalize phone number or JID to standard JID format
 *
 * Accepts two formats:
 * - Phone number: 5511999999999 (country code + number, no symbols)
 * - JID: 5511999999999@s.whatsapp.net
 *
 * For phone numbers, uses Baileys onWhatsApp() to convert to JID and validate existence.
 * This handles WhatsApp's LID system automatically.
 *
 * @param identifier - Phone number (5511999999999) or JID (5511999999999@s.whatsapp.net)
 * @returns Normalized JID in format: number@s.whatsapp.net
 * @throws Error if number doesn't exist on WhatsApp
 *
 * @example
 * // Phone number
 * const jid = await normalizeJid('5511999999999');
 * // Returns: '5511999999999@s.whatsapp.net'
 *
 * @example
 * // Already a JID
 * const jid = await normalizeJid('5511999999999@s.whatsapp.net');
 * // Returns: '5511999999999@s.whatsapp.net'
 */
export async function normalizeJid(identifier: string): Promise<string> {
  // Already a JID, return as-is
  if (isJid(identifier)) {
    return identifier;
  }

  // Phone number - convert to JID using onWhatsApp
  const sock = getBaileysSocket();
  const response = await sock.onWhatsApp(identifier);

  if (response === undefined) {
    throw new Error(
      `WhatsApp lookup failed for ${identifier} (socket unavailable or request timed out)`
    );
  }

  const [result] = response;
  if (!result?.exists) {
    throw new Error(`Phone number ${identifier} is not registered on WhatsApp`);
  }

  return result.jid;
}
