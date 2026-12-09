import * as Sentry from '@sentry/node';

const dsn = process.env.SENTRY_DSN_NODE;

/**
 * Never ship request bodies: they are users' messages, and on the Cloud API
 * client the raw `/webhook` payload. `maxRequestBodySize: 'none'` stops the body
 * being captured; the hooks drop anything that still lands on an error or a
 * sampled transaction.
 */
function scrubRequest<
  T extends {
    request?: {
      data?: unknown;
      query_string?: unknown;
      cookies?: unknown;
      headers?: Record<string, string>;
    };
  },
>(event: T): T {
  if (event.request) {
    delete event.request.data;
    delete event.request.query_string;
    delete event.request.cookies;
    // /metrics takes the API key as a Bearer token and the other routes take
    // X-API-Key; strip both so a key never rides along in an error event.
    if (event.request.headers) {
      for (const key of Object.keys(event.request.headers)) {
        const lower = key.toLowerCase();
        if (lower === 'authorization' || lower === 'proxyauthorization' || lower === 'x-api-key') {
          delete event.request.headers[key];
        }
      }
    }
  }
  return event;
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
  });
}

export { Sentry, scrubRequest };
