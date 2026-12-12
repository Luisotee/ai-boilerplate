/** Reject CR/LF and other control characters: they would start a new vCard line. */
// eslint-disable-next-line no-control-regex -- rejecting those characters is the point
const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;
/** Same class, global: `replace` with the non-global regex strips only the first. */
// eslint-disable-next-line no-control-regex -- rejecting those characters is the point
const CONTROL_CHAR_RE_GLOBAL = /[\u0000-\u001f\u007f]/g;

/** Escape a value for a vCard 3.0 text property (RFC 2426 §4). */
function escapeVCardText(value: string): string {
  return value
    .replace(/\\/g, '\\\\')
    .replace(/\r\n|\r|\n/g, '\\n')
    .replace(/;/g, '\\;')
    .replace(/,/g, '\\,');
}

function hasControlChars(value: string | undefined): boolean {
  return typeof value === 'string' && CONTROL_CHAR_RE.test(value);
}

export interface ContactInfo {
  name: string;
  phone: string;
  email?: string;
  organization?: string;
}

/**
 * Build vCard 3.0 format string from contact information
 *
 * @param contact - Contact information object
 * @returns vCard formatted string
 */
export function buildVCard(contact: ContactInfo): string {
  const lines: string[] = ['BEGIN:VCARD', 'VERSION:3.0', `FN:${escapeVCardText(contact.name)}`];

  // Phone number with WhatsApp ID (waid) if possible
  const phoneDigits = contact.phone.replace(/\D/g, ''); // Remove non-digits
  // The TEL value is not a text property, but it still must stay on one line.
  lines.push(
    `TEL;type=CELL;type=VOICE;waid=${phoneDigits}:${contact.phone.replace(CONTROL_CHAR_RE_GLOBAL, '')}`
  );

  // Optional fields
  if (contact.email) {
    lines.push(`EMAIL:${escapeVCardText(contact.email)}`);
  }

  if (contact.organization) {
    lines.push(`ORG:${escapeVCardText(contact.organization)}`);
  }

  lines.push('END:VCARD');

  return lines.join('\n');
}

/**
 * Validate contact information before building vCard
 */
export function validateContactInfo(
  contact: ContactInfo
): { valid: true } | { valid: false; error: string } {
  if (!contact.name || contact.name.trim().length === 0) {
    return { valid: false, error: 'Contact name is required' };
  }

  if (!contact.phone || contact.phone.trim().length === 0) {
    return { valid: false, error: 'Contact phone is required' };
  }

  // A newline would inject extra vCard properties into the delivered card.
  if (
    hasControlChars(contact.name) ||
    hasControlChars(contact.phone) ||
    hasControlChars(contact.email) ||
    hasControlChars(contact.organization)
  ) {
    return { valid: false, error: 'Contact fields must not contain control characters' };
  }

  // Basic phone validation (should contain digits)
  const phoneDigits = contact.phone.replace(/\D/g, '');
  if (phoneDigits.length < 5) {
    return { valid: false, error: 'Invalid phone number format' };
  }

  // Email validation if provided
  if (contact.email && !contact.email.includes('@')) {
    return { valid: false, error: 'Invalid email format' };
  }

  return { valid: true };
}
