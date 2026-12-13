import './instrument.js';
import { Sentry } from './instrument.js';
import { installLibsignalConsoleFilter } from './utils/console-filter.js';
import { config } from './config.js';
import { hasValidApiKey, hasValidMetricsKey } from './utils/api-key.js';
import { allowUnauthenticatedRequest } from './utils/unauth-budget.js';

// Unauthenticated requests have no API-key check to slow them down; these are
// generous per-IP, one-minute budgets.
const FAILED_AUTH_MAX_PER_MINUTE = 20;
import { logger } from './logger.js';
import Fastify from 'fastify';
import FastifySwagger from '@fastify/swagger';
import FastifySwaggerUI from '@fastify/swagger-ui';
import FastifyMultipart, { ajvFilePlugin } from '@fastify/multipart';
import FastifyCors from '@fastify/cors';
import FastifyRateLimit from '@fastify/rate-limit';
import {
  serializerCompiler,
  validatorCompiler,
  jsonSchemaTransform,
  type ZodTypeProvider,
} from 'fastify-type-provider-zod';
import { initializeWhatsApp, shutdownWhatsApp } from './whatsapp.js';
import { registerHealthRoutes } from './routes/health.js';
import { registerMetricsRoutes } from './routes/metrics.js';
import { registerConnectionRoutes } from './routes/connection.js';
import { registerMessagingRoutes } from './routes/messaging.js';
import { registerMediaRoutes } from './routes/media.js';
import { registerOperationsRoutes } from './routes/operations.js';
import { registerGroupsRoutes } from './routes/groups.js';

// libsignal dumps Signal session keys through console.info/warn; drop them before
// any socket exists. Imports are hoisted, but libsignal only logs at runtime.
installLibsignalConsoleFilter();

/**
 * Transform function that handles both Zod and plain JSON Schema.
 * Pattern based on fastify-zod-openapi's approach of passing through non-Zod schemas.
 *
 * @see https://www.npmjs.com/package/fastify-zod-openapi
 * "This library assumes that if a response schema provided is not a Zod Schema,
 *  it is a JSON Schema and will naively pass it straight through"
 */
function createMixedSchemaTransform() {
  const multipartRoutes = [
    '/whatsapp/send-image',
    '/whatsapp/send-document',
    '/whatsapp/send-audio',
    '/whatsapp/send-video',
  ];

  return function mixedTransform(transformObject: Parameters<typeof jsonSchemaTransform>[0]) {
    const { schema, url } = transformObject;

    // Multipart routes use plain JSON Schema - pass through unchanged
    if (multipartRoutes.includes(url)) {
      return { schema, url };
    }

    // All other routes use Zod - apply Zod transformation
    // Pass through the full transform object, not just schema and url
    return jsonSchemaTransform(transformObject);
  };
}

async function start() {
  // Validate required security config
  if (!config.whatsappApiKey) {
    throw new Error('WHATSAPP_API_KEY environment variable is required');
  }
  if (!config.aiApiKey) {
    throw new Error('AI_API_KEY environment variable is required');
  }

  // Initialize Fastify with built-in Pino logger and ZodTypeProvider
  // pino-pretty only in development: production (NODE_ENV=production, set in
  // the Dockerfile) emits plain JSON lines, which log shippers can parse and
  // which avoid pino-pretty's worker-thread transport overhead.
  const isDev = process.env.NODE_ENV !== 'production';
  const app = Fastify({
    // Per-IP budgets (auth attempts, webhook) key on request.ip. Behind a
    // same-host reverse proxy every request would look like 127.0.0.1 and share
    // one global budget, so honour X-Forwarded-For from loopback peers only: a
    // directly connected remote client can never spoof it.
    trustProxy: 'loopback',
    logger: {
      level: config.logLevel,
      ...(isDev && {
        transport: {
          target: 'pino-pretty',
          options: {
            translateTime: 'HH:MM:ss Z',
            ignore: 'pid,hostname',
          },
        },
      }),
    },
    ajv: {
      // Wrapped: fastify's Ajv typing wants a plugin that returns the Ajv instance.
      plugins: [
        (ajv: Parameters<typeof ajvFilePlugin>[0]) => {
          ajvFilePlugin(ajv);
          return ajv;
        },
      ],
    },
  }).withTypeProvider<ZodTypeProvider>();

  // Set Zod validators and serializers
  app.setValidatorCompiler(validatorCompiler);
  app.setSerializerCompiler(serializerCompiler);

  // Register CORS — parse allowed origins from env, block all if empty
  const corsOrigins = config.corsOrigins
    ? config.corsOrigins
        .split(',')
        .map((o) => o.trim())
        .filter(Boolean)
    : [];
  await app.register(FastifyCors, {
    origin: corsOrigins.length > 0 ? corsOrigins : false,
  });

  // API Key authentication hook
  app.addHook('onRequest', async (request, reply) => {
    const path = request.url.split('?')[0];
    if (path.startsWith('/health') || (config.docsEnabled && path.startsWith('/docs'))) {
      return;
    }
    // /metrics takes the API key as X-API-Key or a bearer token for a scraper.
    if (
      config.metricsEnabled &&
      path === '/metrics' &&
      hasValidMetricsKey(request.headers, config.whatsappApiKey)
    ) {
      return;
    }
    if (!hasValidApiKey(request.headers['x-api-key'], config.whatsappApiKey)) {
      // Counted before the 401: the rate limiter never sees rejected requests,
      // so without this budget key guessing is unlimited.
      if (!allowUnauthenticatedRequest('auth', request.ip, FAILED_AUTH_MAX_PER_MINUTE)) {
        return reply.code(429).send({ error: 'Too many failed authentication attempts' });
      }
      app.log.warn({ url: request.url, ip: request.ip }, 'Unauthorized request');
      return reply.code(401).send({ error: 'Invalid or missing API key' });
    }
  });

  // Register rate limiting
  await app.register(FastifyRateLimit, {
    max: config.rateLimitGlobal,
    timeWindow: '1 minute',
    // Authenticated inter-service calls are exempt: they all share the AI API's
    // IP, so a per-IP budget would throttle legitimate bot traffic. The auth hook
    // above runs first (route-level rate-limit hooks run last), so bad-key
    // requests get a 401 without ever being counted — the limiter does NOT
    // throttle API-key guessing.
    allowList: (req) =>
      req.url.startsWith('/health') ||
      (config.metricsEnabled &&
        req.url.split('?')[0] === '/metrics' &&
        hasValidMetricsKey(req.headers, config.whatsappApiKey)) ||
      hasValidApiKey(req.headers['x-api-key'], config.whatsappApiKey),
  });

  // Register multipart for file uploads
  await app.register(FastifyMultipart, {
    attachFieldsToBody: true,
    limits: {
      fileSize: 50 * 1024 * 1024, // 50MB max file size
    },
  });

  // Swagger UI + OpenAPI JSON are unauthenticated: only when API_DOCS_ENABLED=true.
  if (config.docsEnabled) {
    // Register Swagger for OpenAPI docs
    await app.register(FastifySwagger, {
      openapi: {
        openapi: '3.0.3',
        info: {
          title: 'WhatsApp REST API',
          description: 'REST API for WhatsApp messaging via Baileys',
          version: '1.0.0',
        },
        servers: [{ url: `http://localhost:${config.server.port}`, description: 'Development' }],
        tags: [
          { name: 'Health', description: 'Health check endpoints' },
          { name: 'Messaging', description: 'Text messaging, reactions, typing' },
          { name: 'Media', description: 'Images, videos, documents, audio' },
          { name: 'Operations', description: 'Edit, delete, forward messages' },
          { name: 'Groups', description: 'Groups shared by the bot and a user' },
        ],
        components: {
          securitySchemes: {
            ApiKeyAuth: {
              type: 'apiKey',
              in: 'header',
              name: 'X-API-Key',
              description: 'API key for authentication',
            },
          },
        },
        security: [{ ApiKeyAuth: [] }],
      },
      transform: createMixedSchemaTransform(),
    });

    // Register Swagger UI
    await app.register(FastifySwaggerUI, {
      routePrefix: '/docs',
      uiConfig: {
        docExpansion: 'list',
        deepLinking: false,
      },
    });
  }

  // Initialize WhatsApp connection (Baileys)
  app.log.info('Initializing WhatsApp connection...');
  await initializeWhatsApp();

  // Register API routes
  await registerHealthRoutes(app);
  await registerConnectionRoutes(app);
  await registerMessagingRoutes(app);
  await registerMediaRoutes(app);
  await registerOperationsRoutes(app);
  await registerGroupsRoutes(app);
  if (config.metricsEnabled) await registerMetricsRoutes(app);

  // Sentry Fastify error handler — must be registered after all routes
  if (process.env.SENTRY_DSN_NODE) {
    Sentry.setupFastifyErrorHandler(app);
  }

  // Start server
  await app.listen({ port: config.server.port, host: config.server.host });

  app.log.info('='.repeat(60));
  app.log.info(`WhatsApp REST API listening on http://${config.server.host}:${config.server.port}`);
  if (config.docsEnabled) {
    app.log.info(`API Docs: http://localhost:${config.server.port}/docs`);
    app.log.info(`OpenAPI JSON: http://localhost:${config.server.port}/docs/json`);
  }
  // The whitelist is read live from the AI API (services/live-whitelist.ts),
  // not from this client's env; it is logged when first fetched.
  app.log.info('User whitelist: read live from the AI API (GET /chat/whitelist)');
  app.log.info('='.repeat(60));

  // Graceful shutdown, inside the Baileys service's stop_grace_period (20s):
  // 1. app.close() stops accepting requests and gets a SHUTDOWN_HEAD_START_MS
  //    head start, so a send already inside sock.sendMessage (a broadcast text)
  //    can finish and be recorded "sent" instead of being cut by step 2.
  // 2. shutdownWhatsApp() fails queued sends, ends the socket and waits up to 3s
  //    for a pending creds.json write (by ~7s, well before the grace ends).
  // 3. app.close() gets at most SHUTDOWN_DRAIN_MS more (a long media upload can
  //    hold it for SEND_TIMEOUT_MS), then Sentry flushes and we exit 0.
  // Worst case 4 + 3 + 8 + 2 = 17s. Runs once even if a second signal arrives;
  // errors while closing are logged, never rethrown.
  const SHUTDOWN_HEAD_START_MS = 4000;
  const SHUTDOWN_DRAIN_MS = 8000;
  let shuttingDown = false;
  for (const signal of ['SIGTERM', 'SIGINT'] as const) {
    process.on(signal, async () => {
      if (shuttingDown) return;
      shuttingDown = true;
      app.log.info({ signal }, 'Received shutdown signal, shutting down gracefully...');
      const closing = app.close().then(
        () => true,
        (err: unknown) => {
          app.log.error({ err }, 'Error during graceful shutdown');
          return true;
        }
      );
      await settlesWithin(closing, SHUTDOWN_HEAD_START_MS);
      try {
        await shutdownWhatsApp();
      } catch (err) {
        app.log.error({ err }, 'Error shutting down WhatsApp');
      }
      if (!(await settlesWithin(closing, SHUTDOWN_DRAIN_MS))) {
        app.log.warn('HTTP requests still running at shutdown; exiting anyway');
      }
      await Sentry.close(2000);
      process.exit(0);
    });
  }
}

/** Wait for `promise`, at most `ms`. True when it settled in time. */
async function settlesWithin(promise: Promise<unknown>, ms: number): Promise<boolean> {
  let timer: NodeJS.Timeout | undefined;
  const timeout = new Promise<false>((resolve) => {
    timer = setTimeout(() => resolve(false), ms);
  });
  try {
    return await Promise.race([promise.then(() => true as const), timeout]);
  } finally {
    clearTimeout(timer);
  }
}

async function shutdownWithError(err: unknown, message: string): Promise<never> {
  Sentry.captureException(err);
  logger.fatal({ err }, message);
  // Sentry transport is async; flush before exiting or the event is lost.
  await Sentry.close(2000);
  process.exit(1);
}

start().catch((error) => {
  void shutdownWithError(error, 'Failed to start server');
});

process.on('unhandledRejection', (reason) => {
  void shutdownWithError(reason, 'Unhandled rejection');
});
