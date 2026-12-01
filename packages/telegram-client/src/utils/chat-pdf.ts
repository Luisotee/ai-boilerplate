/**
 * Size cap for a PDF sent in a chat. Lower than the knowledge base's 50 MB
 * (KB_MAX_FILE_SIZE_MB) because a chat PDF travels as base64 JSON through this
 * client and the AI API, which holds it in memory several times over.
 *
 * Duplicated verbatim in all three clients (whatsapp-client/tests/unit/chat-pdf-copies.test.ts);
 * the AI API enforces the same CHAT_PDF_MAX_MB again.
 */

export const DEFAULT_CHAT_PDF_MAX_MB = 20;

export function chatPdfMaxMb(): number {
  const n = Number.parseInt(process.env.CHAT_PDF_MAX_MB ?? '', 10);
  return Number.isFinite(n) && n > 0 ? n : DEFAULT_CHAT_PDF_MAX_MB;
}

export function isChatPdfTooLarge(sizeBytes: number | null | undefined): boolean {
  return typeof sizeBytes === 'number' && sizeBytes > chatPdfMaxMb() * 1024 * 1024;
}

/** Bytes a base64 string decodes to. */
export function base64DecodedSize(base64: string): number {
  const padding = base64.endsWith('==') ? 2 : base64.endsWith('=') ? 1 : 0;
  return Math.floor((base64.length * 3) / 4) - padding;
}

/** What the user is told when a PDF is over the cap. */
export function chatPdfTooLargeText(): string {
  return `Sorry, that PDF is larger than the ${chatPdfMaxMb()} MB limit for documents in a chat. Please send a smaller file, or just the part that matters.`;
}
