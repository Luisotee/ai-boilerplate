import { afterEach, describe, expect, it } from 'vitest';
import {
  base64DecodedSize,
  chatPdfMaxMb,
  chatPdfTooLargeText,
  isChatPdfTooLarge,
} from '../../src/utils/chat-pdf.js';

const MB = 1024 * 1024;

describe('chat PDF size cap', () => {
  afterEach(() => {
    delete process.env.CHAT_PDF_MAX_MB;
  });

  it('defaults to 20 MB, lower than the 50 MB knowledge-base cap', () => {
    expect(chatPdfMaxMb()).toBe(20);
    expect(isChatPdfTooLarge(20 * MB)).toBe(false);
    expect(isChatPdfTooLarge(20 * MB + 1)).toBe(true);
  });

  it('reads CHAT_PDF_MAX_MB, ignoring junk', () => {
    process.env.CHAT_PDF_MAX_MB = '5';
    expect(chatPdfMaxMb()).toBe(5);
    expect(isChatPdfTooLarge(6 * MB)).toBe(true);
    for (const junk of ['', 'abc', '0', '-3']) {
      process.env.CHAT_PDF_MAX_MB = junk;
      expect(chatPdfMaxMb()).toBe(20);
    }
  });

  it('does not refuse an unknown size', () => {
    expect(isChatPdfTooLarge(undefined)).toBe(false);
    expect(isChatPdfTooLarge(null)).toBe(false);
  });

  it('measures base64 without decoding it', () => {
    for (const n of [0, 1, 2, 3, 100, 1001]) {
      expect(base64DecodedSize(Buffer.alloc(n, 7).toString('base64'))).toBe(n);
    }
  });

  it('tells the user the limit in English', () => {
    process.env.CHAT_PDF_MAX_MB = '12';
    expect(chatPdfTooLargeText()).toContain('12 MB');
  });
});
