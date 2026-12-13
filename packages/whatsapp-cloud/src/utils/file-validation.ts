export const ALLOWED_MIMETYPES = {
  image: ['image/jpeg', 'image/png', 'image/webp'],
  document: [
    'application/pdf',
    'application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.ms-excel',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/vnd.ms-powerpoint',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'text/plain',
    'application/zip',
  ],
  audio: ['audio/mpeg', 'audio/ogg', 'audio/mp4', 'audio/aac'],
  video: ['video/mp4', 'video/3gpp'],
};

export const MAX_FILE_SIZES = {
  image: 16 * 1024 * 1024, // 16MB
  document: 50 * 1024 * 1024, // 50MB
  audio: 16 * 1024 * 1024, // 16MB
  video: 50 * 1024 * 1024, // 50MB
};

export interface FileValidationResult {
  valid: boolean;
  error?: string;
}

/**
 * The bare type of a MIME value: no parameters, lower-cased.
 *
 * Platform APIs report parameters (`audio/ogg; codecs=opus` for a WhatsApp
 * voice note), so comparing the raw header against the allowlist would reject
 * every voice note.
 */
export function normalizeMimeType(mimetype: string): string {
  return mimetype.split(';')[0]!.trim().toLowerCase();
}

export function validateMediaFile(
  mimetype: string,
  size: number,
  mediaType: 'image' | 'document' | 'audio' | 'video'
): FileValidationResult {
  // Validate type
  if (!ALLOWED_MIMETYPES[mediaType].includes(normalizeMimeType(mimetype))) {
    return {
      valid: false,
      error: `Invalid file type. Allowed types: ${ALLOWED_MIMETYPES[mediaType].join(', ')}`,
    };
  }

  // Validate size
  if (size > MAX_FILE_SIZES[mediaType]) {
    const maxMB = (MAX_FILE_SIZES[mediaType] / (1024 * 1024)).toFixed(0);
    return {
      valid: false,
      error: `File too large. Maximum size for ${mediaType}: ${maxMB}MB`,
    };
  }

  return { valid: true };
}

/**
 * The image MIME type implied by a buffer's magic bytes, or null when the bytes
 * are not a JPEG, PNG or WebP image. Chat images are only forwarded under one of
 * those types, whatever the sender declared.
 */
export function sniffImageMime(buffer: Buffer): string | null {
  if (buffer.length >= 3 && buffer[0] === 0xff && buffer[1] === 0xd8 && buffer[2] === 0xff) {
    return 'image/jpeg';
  }
  if (
    buffer.length >= 8 &&
    buffer[0] === 0x89 &&
    buffer[1] === 0x50 &&
    buffer[2] === 0x4e &&
    buffer[3] === 0x47 &&
    buffer[4] === 0x0d &&
    buffer[5] === 0x0a &&
    buffer[6] === 0x1a &&
    buffer[7] === 0x0a
  ) {
    return 'image/png';
  }
  if (
    buffer.length >= 12 &&
    buffer.toString('ascii', 0, 4) === 'RIFF' &&
    buffer.toString('ascii', 8, 12) === 'WEBP'
  ) {
    return 'image/webp';
  }
  return null;
}
