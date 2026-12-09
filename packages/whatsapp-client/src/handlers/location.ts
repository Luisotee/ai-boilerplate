import type { proto } from '@whiskeysockets/baileys';
import { locale } from '../locale.js';

/** A location pin the user shared, in WGS84 degrees. */
export interface SharedLocation {
  latitude: number;
  longitude: number;
  /** Place name / address / comment, when WhatsApp sent one. */
  label?: string;
}

/**
 * Read a shared location from a NORMALIZED message (after
 * `normalizeMessageContent`). Static pins come as `locationMessage`; a live
 * location starts as `liveLocationMessage` — only its first message is taken,
 * so the moving updates of a live share don't each trigger an AI reply.
 */
export function extractLocation(content: proto.IMessage | null | undefined): SharedLocation | null {
  const pin = content?.locationMessage;
  const live = content?.liveLocationMessage;
  if (live && Number(live.sequenceNumber ?? 0) > 0) return null;
  const source = pin ?? live;
  if (!source) return null;

  const latitude = Number(source.degreesLatitude);
  const longitude = Number(source.degreesLongitude);
  if (
    !Number.isFinite(latitude) ||
    !Number.isFinite(longitude) ||
    Math.abs(latitude) > 90 ||
    Math.abs(longitude) > 180 ||
    (latitude === 0 && longitude === 0)
  ) {
    return null;
  }

  const parts = pin ? [pin.name, pin.address, pin.comment] : [live?.caption];
  const label = parts
    .filter((p): p is string => !!p && !!p.trim())
    .join(' — ')
    .trim();
  return { latitude, longitude, ...(label ? { label } : {}) };
}

/** History/AI text for a shared location: `[Location: lat, lng — label]`. */
export function locationMarker(location: SharedLocation): string {
  const coords = `${location.latitude.toFixed(5)}, ${location.longitude.toFixed(5)}`;
  return location.label
    ? `[${locale.locationLabel}: ${coords} — ${location.label}]`
    : `[${locale.locationLabel}: ${coords}]`;
}
