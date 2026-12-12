/**
 * Group-membership questions, answered from the group cache.
 *
 *  - `groupHasWhitelistedMember`: GROUP_GATING=membership — is this group in
 *    scope because one of its participants is whitelisted?
 *  - `findSharedGroups`: which groups does a requesting user share with the bot?
 *    Backs `POST /whatsapp/shared-groups`, which the AI API's shared-group tools
 *    call with identifiers taken from the user's DB row.
 *
 * Both match participants with the whitelist matcher (`utils/whitelist.ts`), so
 * there is exactly one definition of "this identifier refers to that person":
 * a phone entry matches a phone JID, a LID matches only verbatim, and digits
 * never cross namespaces (a LID's digits are not a phone).
 *
 * Every failure here can only cause a false NEGATIVE (a group not detected),
 * never a false-positive grant.
 */

import type { GroupMetadata, GroupParticipant, WASocket } from '@whiskeysockets/baileys';
import { logger } from '../logger.js';
import { MAX_SHARED_GROUPS } from '../schemas/groups.js';
import { isLid, stripDeviceSuffix } from '../utils/jid.js';
import { isWhitelisted, parseWhitelist, type Whitelist } from '../utils/whitelist.js';
import {
  getGroupMetadataBounded,
  getGroupMetadataFresh,
  getParticipatingGroups,
} from './group-cache.js';

/**
 * Ceiling on the metadata lookup behind a membership gate. Longer than the
 * subject lookup's 3s because a timeout here DROPS the message (fail closed)
 * rather than merely leaving it nameless; the fetch keeps running and warms
 * the cache for the next message.
 */
const GATE_TIMEOUT_MS = 10_000;

/** Every identifier a participant is known by, device suffix stripped. */
function participantIds(p: GroupParticipant): string[] {
  return [p.id, p.lid, p.phoneNumber]
    .filter((v): v is string => typeof v === 'string' && v.length > 0)
    .map(stripDeviceSuffix);
}

/**
 * The phone JID behind a LID participant, via Baileys' LID↔PN store.
 *
 * Quiet on a miss (debug, not warn): it runs once per LID participant of a
 * group, and a cold mapping is normal — `resolveLidToPhone` in utils/jid.ts
 * would log a warning for every one of them.
 */
async function lidToPhoneJid(sock: WASocket, lid: string): Promise<string | null> {
  try {
    const pn = await sock.signalRepository?.lidMapping?.getPNForLID?.(lid);
    if (!pn) return null;
    const stripped = stripDeviceSuffix(pn);
    return stripped.endsWith('@s.whatsapp.net') ? stripped : null;
  } catch (error) {
    logger.debug({ error, lid }, 'LID→PN lookup failed during group membership check');
    return null;
  }
}

/**
 * True if any participant matches `wl`: first a cheap synchronous pass over the
 * identifiers the metadata already carries, then — only on the no-match path —
 * the LID→PN fallback for LID-only participants.
 */
async function anyParticipantMatches(
  sock: WASocket,
  meta: GroupMetadata,
  wl: Whitelist
): Promise<boolean> {
  return (await matchingParticipant(sock, meta, wl)) !== null;
}

/** The first participant matching `wl` (same two passes), or null. */
async function matchingParticipant(
  sock: WASocket,
  meta: GroupMetadata,
  wl: Whitelist
): Promise<GroupParticipant | null> {
  const participants = meta.participants ?? [];
  const direct = participants.find((p) => participantIds(p).some((id) => isWhitelisted(wl, id)));
  if (direct) return direct;
  for (const p of participants) {
    if (p.phoneNumber || !p.id || !isLid(p.id)) continue;
    const pn = await lidToPhoneJid(sock, stripDeviceSuffix(p.id));
    if (pn && isWhitelisted(wl, pn)) return p;
  }
  return null;
}

/**
 * GROUP_GATING=membership: is `groupJid` in scope because it has a whitelisted
 * member? Fails closed — an unknown group, a failed lookup or a timeout all
 * answer false, and the caller skips the message.
 */
export async function groupHasWhitelistedMember(
  sock: WASocket,
  groupJid: string,
  wl: Whitelist
): Promise<boolean> {
  if (wl.size === 0) return true;
  const meta = await getGroupMetadataBounded(sock, groupJid, GATE_TIMEOUT_MS);
  if (!meta) {
    logger.warn({ groupJid }, 'Group metadata unavailable; treating group as out of scope');
    return false;
  }
  return anyParticipantMatches(sock, meta, wl);
}

export interface RequesterIdentity {
  jid?: string | null;
  lid?: string | null;
  phone?: string | null;
}

export interface SharedGroupInfo {
  groupJid: string;
  subject: string;
  /** The requester is an admin of the group (admin or superadmin). */
  isAdmin: boolean;
}

/**
 * A one-person "whitelist" of the requester's identifiers, so participant
 * matching reuses the exact rules of the real whitelist.
 */
function requesterMatcher(requester: RequesterIdentity): Whitelist {
  const entries = [requester.jid, requester.lid, requester.phone]
    .filter((v): v is string => typeof v === 'string' && v.trim().length > 0)
    .map((v) => stripDeviceSuffix(v.trim()))
    // A comma would split one identifier into two entries.
    .filter((v) => !v.includes(','));
  return parseWhitelist(entries.join(','));
}

/**
 * The groups (of those the bot participates in) that `requester` is a member
 * of. Throws if the fleet query fails — the route turns that into a 500 and
 * the AI API refuses, rather than reporting "no shared groups".
 */
export async function findSharedGroups(
  sock: WASocket,
  requester: RequesterIdentity
): Promise<SharedGroupInfo[]> {
  const matcher = requesterMatcher(requester);
  if (matcher.size === 0) return [];

  const groups = await getParticipatingGroups(sock);
  const shared: SharedGroupInfo[] = [];
  for (const groupJid of Object.keys(groups)) {
    if (shared.length >= MAX_SHARED_GROUPS) break;
    // The fleet snapshot first narrows the live lookups to plausible candidates:
    // resolving every fleet group fresh put one round-trip per group (often
    // hundreds) on the request path. A snapshot hit is then re-resolved live,
    // because this answer authorizes posting/scheduling into the group and the
    // snapshot can be up to 60s old (and survives a missed removal). A
    // snapshot miss is a false negative only, which this module accepts; a
    // fresh lookup that fails drops the group.
    const snapshot = groups[groupJid];
    if (!snapshot || !(await matchingParticipant(sock, snapshot, matcher))) continue;
    const meta = await getGroupMetadataFresh(sock, groupJid, GATE_TIMEOUT_MS);
    if (!meta) continue;
    const participant = await matchingParticipant(sock, meta, matcher);
    if (participant) {
      const isAdmin = participant.admin === 'admin' || participant.admin === 'superadmin';
      shared.push({ groupJid, subject: meta.subject || groupJid, isAdmin });
    }
  }
  return shared;
}
