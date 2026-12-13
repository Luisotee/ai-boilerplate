import * as Sentry from '@sentry/node';

const dsn = process.env.SENTRY_DSN_NODE;

/**
 * A run of digits that reads as a phone number, separators allowed (E.164 with
 * `+`, spaces, dots, dashes, parentheses). Requires at least eight digits, so
 * dates, durations and ids are left alone.
 */
const PHONE_LIKE_RE = /\+?\d(?:[\s().-]?\d){7,14}/g;

/** Any absolute URL, so its query string (a token can ride there) can go. */
const URL_RE = /https?:\/\/[^\s"'<>]+/g;

/**
 * A Telegram bot token in an API URL path: `https://api.telegram.org/bot<id>:<secret>/…`.
 * Dropping a URL's query does not touch the path, and the id's digits are long
 * enough for the phone regex to mask only them, leaving the secret after the
 * colon exposed: the whole token is masked first.
 */
const BOT_TOKEN_RE = /\/bot\d+:[A-Za-z0-9_-]+/g;

/** Drop the query and fragment of a URL: `?hub.verify_token=…` never leaves. */
function stripUrlSecrets(url: string): string {
  const cut = url.search(/[?#]/);
  return cut === -1 ? url : url.slice(0, cut);
}

/**
 * Mask phone-like numbers, bot tokens and URL query strings inside free text.
 * Meta error bodies embed the recipient's phone number, a webhook verification
 * URL carries `?hub.verify_token=`, and Telegram API URLs carry the bot token in
 * the path: none may reach the Sentry processor.
 */
function scrubText(text: string): string {
  return text
    .replace(BOT_TOKEN_RE, '/bot[token]')
    .replace(URL_RE, (url) => stripUrlSecrets(url))
    .replace(PHONE_LIKE_RE, '[phone]');
}

/**
 * Never ship request bodies: they are users' messages, and on the Cloud API
 * client the raw `/webhook` payload. `maxRequestBodySize: 'none'` stops the body
 * being captured; the hooks drop anything that still lands on an error or a
 * sampled transaction, including in exception values and breadcrumbs.
 */
function scrubRequest<
  T extends {
    request?: {
      data?: unknown;
      query_string?: unknown;
      cookies?: unknown;
      url?: string;
      headers?: Record<string, string>;
    };
    exception?: { values?: Array<{ value?: string }> };
    breadcrumbs?: Array<{ message?: string; data?: Record<string, unknown> }>;
  },
>(event: T): T {
  if (event.request) {
    delete event.request.data;
    delete event.request.query_string;
    delete event.request.cookies;
    if (event.request.url) {
      event.request.url = stripUrlSecrets(event.request.url);
    }
    // /metrics takes the API key as a Bearer token and the other routes take
    // X-API-Key; strip both so a key never rides along in an error event.
    // Telegram verifies /webhook with its own secret header, which is the only
    // authentication on that route: scrub it too (and cookies).
    if (event.request.headers) {
      for (const key of Object.keys(event.request.headers)) {
        const lower = key.toLowerCase();
        if (
          lower === 'authorization' ||
          lower === 'proxyauthorization' ||
          lower === 'x-api-key' ||
          lower === 'x-telegram-bot-api-secret-token' ||
          lower === 'cookie' ||
          lower === 'set-cookie'
        ) {
          delete event.request.headers[key];
        }
      }
    }
  }
  for (const value of event.exception?.values ?? []) {
    if (typeof value.value === 'string') {
      value.value = scrubText(value.value);
    }
  }
  for (const crumb of event.breadcrumbs ?? []) {
    if (typeof crumb.message === 'string') {
      crumb.message = scrubText(crumb.message);
    }
    for (const [key, value] of Object.entries(crumb.data ?? {})) {
      if (typeof value === 'string' && crumb.data) {
        crumb.data[key] = scrubText(value);
      }
    }
  }
  return event;
}

/**
 * Tracing is off by default (`SENTRY_TRACES_SAMPLE_RATE=0`), but with it on a
 * span carries the outgoing URL in its description (`…/bot<id>:<secret>/…`) and
 * free-form values in its data, so the event hooks alone would leave a second
 * way out. Scrub descriptions and string data the same way as an event.
 */
function scrubSpan<
  T extends {
    description?: string;
    data?: Record<string, unknown>;
  },
>(span: T): T {
  if (typeof span.description === 'string') {
    span.description = scrubText(span.description);
  }
  for (const [key, value] of Object.entries(span.data ?? {})) {
    if (!span.data) break;
    if (typeof value === 'string') {
      span.data[key] = scrubText(value);
    } else if (Array.isArray(value)) {
      span.data[key] = value.map((item) => (typeof item === 'string' ? scrubText(item) : item));
    }
  }
  return span;
}

if (dsn) {
  Sentry.init({
    dsn,
    environment: process.env.SENTRY_ENVIRONMENT ?? process.env.NODE_ENV ?? 'development',
    tracesSampleRate: Number(process.env.SENTRY_TRACES_SAMPLE_RATE ?? '0'),
    serverName: 'telegram-client',
    sendDefaultPii: false,
    integrations: [Sentry.httpIntegration({ maxIncomingRequestBodySize: 'none' })],
    beforeSend: scrubRequest,
    beforeSendTransaction: scrubRequest,
    beforeSendSpan: scrubSpan,
  });
}

export { Sentry, scrubRequest, scrubSpan };
