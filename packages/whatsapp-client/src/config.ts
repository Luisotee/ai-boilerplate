import { config as dotenvConfig, parse as dotenvParse } from 'dotenv';
import { existsSync, readFileSync } from 'fs';
import { dirname, resolve } from 'path';
import { fileURLToPath } from 'url';
import { parseGroupGating } from './utils/gating.js';
import { locale } from './locale.js';

const __dirname = dirname(fileURLToPath(import.meta.url));
const packageRoot = resolve(__dirname, '..');
const monorepoRoot = resolve(packageRoot, '../..');

const rootEnvPath = resolve(monorepoRoot, '.env');
const localEnvPath = resolve(packageRoot, '.env.local');

const rootVars: Record<string, string> = existsSync(rootEnvPath)
  ? dotenvParse(readFileSync(rootEnvPath))
  : {};

if (existsSync(rootEnvPath)) {
  dotenvConfig({ path: rootEnvPath });
}

if (existsSync(localEnvPath)) {
  const localVars = dotenvParse(readFileSync(localEnvPath));
  for (const [key, localValue] of Object.entries(localVars)) {
    const rootValue = rootVars[key];
    if (rootValue !== undefined && rootValue !== localValue) {
      console.warn(`[config] .env.local overrides root .env: ${key}`);
    }
  }
  dotenvConfig({ path: localEnvPath, override: true });
}

// GROUP_GATING=jid|membership — see utils/gating.ts. An unknown value falls back
// to the stricter `jid` rather than failing startup.
const groupGating = parseGroupGating(process.env.GROUP_GATING);
if (groupGating.invalid) {
  console.warn(`[config] Invalid GROUP_GATING "${process.env.GROUP_GATING}", using "jid"`);
}

/** Comma-separated command names (leading `/` and case ignored); empty = none. */
function parseCommandList(raw: string | undefined): string[] {
  return (raw ?? '')
    .split(',')
    .map((entry) => entry.trim().replace(/^\/+/, '').toLowerCase())
    .filter(Boolean);
}

function parseNonNegativeInt(name: string, defaultValue: number): number {
  const raw = process.env[name];
  if (raw === undefined || raw === '') return defaultValue;
  const n = parseInt(raw, 10);
  if (!Number.isFinite(n) || n < 0) {
    console.warn(`[config] Invalid value for ${name}: "${raw}", using default ${defaultValue}`);
    return defaultValue;
  }
  return n;
}

export const config = {
  // The bot's name, shared with the AI API. Here it is one of the names a typed
  // `@Name` group mention is matched against (utils/typed-mention.ts).
  botName: (process.env.BOT_NAME || '').trim(),
  // Group messages starting with one of these commands address the bot by
  // itself (a fork's region command, say), without an @mention.
  selfAddressingCommands: parseCommandList(process.env.SELF_ADDRESSING_COMMANDS),
  // GROUP_MENTION_WINDOW_SECONDS: after a group message mentions the bot, the
  // same sender's next message within this window counts as addressed (e.g. a
  // voice note after "@bot"). 0 disables it.
  mentionWindowMs: parseNonNegativeInt('GROUP_MENTION_WINDOW_SECONDS', 60) * 1000,
  groupGating: groupGating.mode,
  aiApiUrl: process.env.AI_API_URL || 'http://localhost:8000',
  logLevel: process.env.LOG_LEVEL || 'info',
  server: {
    port: parseInt(process.env.WHATSAPP_API_PORT || '3001', 10),
    host: process.env.WHATSAPP_API_HOST || '127.0.0.1',
  },
  // Security
  whatsappApiKey: process.env.WHATSAPP_API_KEY || '',
  aiApiKey: process.env.AI_API_KEY || '',
  corsOrigins: process.env.CORS_ORIGINS || '',
  // Swagger UI and the OpenAPI JSON answer without a key, so they are opt-in.
  docsEnabled: ['true', '1'].includes((process.env.API_DOCS_ENABLED || '').trim().toLowerCase()),
  metricsEnabled: ['true', '1'].includes((process.env.METRICS_ENABLED || '').trim().toLowerCase()),
  rateLimitGlobal: parseInt(process.env.RATE_LIMIT_GLOBAL || '30', 10),
  rateLimitExpensive: parseInt(process.env.RATE_LIMIT_EXPENSIVE || '5', 10),
  // Timeouts
  timeouts: {
    default: parseInt(process.env.FETCH_TIMEOUT_DEFAULT_MS || '30000', 10),
    transcription: parseInt(process.env.FETCH_TIMEOUT_TRANSCRIPTION_MS || '60000', 10),
    tts: parseInt(process.env.FETCH_TIMEOUT_TTS_MS || '45000', 10),
    polling: parseInt(process.env.FETCH_TIMEOUT_POLLING_MS || '5000', 10),
  },
  // Polling
  polling: {
    intervalMs: parseInt(process.env.POLL_INTERVAL_MS || '500', 10),
    maxIterations: parseInt(process.env.POLL_MAX_ITERATIONS || '240', 10),
    maxDurationMs: parseInt(process.env.POLL_MAX_DURATION_MS || '120000', 10),
  },
  // Reconnection strategy
  reconnection: {
    initialDelayMs: parseInt(process.env.RECONNECT_INITIAL_DELAY_MS || '1000', 10),
    maxDelayMs: parseInt(process.env.RECONNECT_MAX_DELAY_MS || '30000', 10),
    maxAttempts: parseInt(process.env.RECONNECT_MAX_ATTEMPTS || '10', 10),
    jitterMs: parseInt(process.env.RECONNECT_JITTER_MS || '500', 10),
    // After maxAttempts failures in a row, retry at this long interval instead
    longDelayMs: parseNonNegativeInt('RECONNECT_LONG_DELAY_MS', 300000),
    // A connection counts as healthy (attempt counter reset) after staying open this long
    stableMs: parseNonNegativeInt('RECONNECT_STABLE_MS', 60000),
    // Wait after a 440 session conflict (another client took over this session)
    conflictDelayMs: parseNonNegativeInt('RECONNECT_CONFLICT_DELAY_MS', 900000),
  },
  // Baileys sends: per-attempt timeout (a send on a dead socket can hang forever)
  sendTimeoutMs: parseNonNegativeInt('SEND_TIMEOUT_MS', 60000),
  // Reply sent when processing a message fails (locale, or ERROR_REPLY_TEXT)
  errorReplyText: locale.errorReply,
  messageSplit: {
    enabled: process.env.MESSAGE_SPLIT_ENABLED !== 'false',
    baseDelayMs: parseNonNegativeInt('MESSAGE_SPLIT_BASE_DELAY_MS', 600),
    perCharMs: parseNonNegativeInt('MESSAGE_SPLIT_PER_CHAR_MS', 25),
    maxDelayMs: parseNonNegativeInt('MESSAGE_SPLIT_MAX_DELAY_MS', 3500),
    maxChunks: parseNonNegativeInt('MESSAGE_SPLIT_MAX_CHUNKS', 5),
  },
} as const;
