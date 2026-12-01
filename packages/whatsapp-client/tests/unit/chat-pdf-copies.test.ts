/**
 * utils/chat-pdf.ts (the chat PDF size cap) is duplicated verbatim in the three
 * TS clients. whatsapp-client holds the reference copy; if this fails, fix it
 * there and `cp` it over the others.
 */

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const REPO_ROOT = resolve(import.meta.dirname, '../../../..');
const read = (path: string) => readFileSync(resolve(REPO_ROOT, path), 'utf8');

describe('chat-pdf.ts copies', () => {
  it.each([
    'packages/whatsapp-cloud/src/utils/chat-pdf.ts',
    'packages/telegram-client/src/utils/chat-pdf.ts',
  ])('%s is byte-identical to the reference', (copy) => {
    expect(read(copy)).toBe(read('packages/whatsapp-client/src/utils/chat-pdf.ts'));
  });
});
