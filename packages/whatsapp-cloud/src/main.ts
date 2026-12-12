import './instrument.js';
import { Sentry } from './instrument.js';
import { config } from './config.js';
import { hasValidApiKey, hasValidMetricsKey } from './utils/api-key.js';
import { allowUnauthenticatedRequest } from './utils/unauth-budget.js';

// Unauthenticated requests have no API-key check to slow them down; these are
// generous per-IP, one-minute budgets.
const FAILED_AUTH_MAX_PER_MINUTE = 20;
const WEBHOOK_MAX_PER_MINUTE = 240;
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
import { logger } from './logger.js';
import { fetchWithTimeout } from './utils/fetch.js';
import { setCloudApiReady } from './services/cloud-state.js';
import { parseDisplayPhoneNumber, setDisplayPhoneNumber } from './services/graph-api.js';
import { registerHealthRoutes } from './routes/health.js';
import { registerMetricsRoutes } from './routes/metrics.js';
import { registerConnectionRoutes } from './routes/connection.js';
import { registerWebhookRoutes } from './routes/webhook.js';
import { registerMessagingRoutes } from './routes/messaging.js';
import { registerMediaRoutes } from './routes/media.js';
import { registerOperationsRoutes } from './routes/operations.js';

/**
 * Transform function that handles both Zod and plain JSON Schema.
 * Multipart routes use plain JSON Schema; all other routes use Zod.
 */
function createMixedSchemaTransform() {
  const multipartRoutes = [
    '/whatsapp/send-image',
    '/whatsapp/send-document',
    '/whatsapp/send-audio',
    '/whatsapp/send-video',
  ];

  // Webhook routes also use plain JSON Schema
  const plainSchemaRoutes = ['/webhook'];

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  return function mixedTransform(transformObject: any) {
    const { schema, url } = transformObject;

    if (multipartRoutes.includes(url) || plainSchemaRoutes.includes(url)) {
      return { schema, url };
    }

    return jsonSchemaTransform(transformObject);
  };
}

/**
 * Validate Cloud API credentials by calling the Graph API.
 * GET https://graph.facebook.com/{version}/{phone_number_id}
 */
async function validateCloudApiCredentials(): Promise<boolean> {
  const { graphApiBaseUrl, graphApiVersion, phoneNumberId, accessToken } = config.meta;

  if (!phoneNumberId || !accessToken) {
    return false;
  }

  try {
    const url = `${graphApiBaseUrl}/${graphApiVersion}/${phoneNumberId}?fields=id,display_phone_number`;
    const response = await fetchWithTimeout(
      url,
      {
        method: 'GET',
        headers: {
          Authorization: `Bearer ${accessToken}`,
        },
      },
      config.timeouts.default
    );

    if (!response.ok) {
      logger.warn(
        { status: response.status },
        'Cloud API credential validation failed — check META_PHONE_NUMBER_ID and META_ACCESS_TOKEN'
      );
      return false;
    }
    try {
      const data = (await response.json()) as { display_phone_number?: string };
      setDisplayPhoneNumber(parseDisplayPhoneNumber(data.display_phone_number));
    } catch {
      // Non-fatal if JSON parsing fails
    }
    return true;
  } catch (error) {
    logger.warn(
      { error },
      'Could not reach Graph API during credential validation — check network connectivity'
    );
    return false;
  }
}

async function start() {
  // Validate required security config
  if (!config.whatsappApiKey) {
    throw new Error('WHATSAPP_CLOUD_API_KEY environment variable is required');
  }
  if (!config.aiApiKey) {
    throw new Error('AI_API_KEY environment variable is required');
  }
  if (!config.meta.phoneNumberId) {
    throw new Error('META_PHONE_NUMBER_ID environment variable is required');
  }
  if (!config.meta.accessToken) {
    throw new Error('META_ACCESS_TOKEN environment variable is required');
  }
  if (!config.meta.appSecret) {
    throw new Error(
      'META_APP_SECRET environment variable is required for webhook signature verification'
    );
  }

  // Initialize Fastify with built-in Pino logger and ZodTypeProvider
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

  // Replace default JSON parser to preserve raw body for webhook HMAC verification.
  // Fastify's default parser discards the original bytes after JSON.parse(), but Meta's
  // webhook signature is computed over the exact raw bytes — so we store them on the request.
  app.removeContentTypeParser('application/json');
  app.addContentTypeParser('application/json', { parseAs: 'buffer' }, (req, body, done) => {
    // parseAs: 'buffer' always yields a Buffer; the type is `string | Buffer` only
    // because Fastify types both parseAs modes with one signature.
    const raw = Buffer.isBuffer(body) ? body : Buffer.from(body);
    (req as unknown as { rawBody: Buffer }).rawBody = raw;
    try {
      done(null, JSON.parse(raw.toString()));
    } catch (err) {
      done(err as Error, undefined);
    }
  });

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
  // Excludes /health, /docs*, and /webhook (Meta needs unauthenticated access)
  app.addHook('onRequest', async (request, reply) => {
    const path = request.url.split('?')[0];
    if (
      path.startsWith('/health') ||
      (config.docsEnabled && path.startsWith('/docs')) ||
      path === '/webhook'
    ) {
      // The webhook is exempt from the API key (the platform signs it), so it
      // needs its own per-IP budget instead of an unbounded JSON/HMAC path.
      if (
        path === '/webhook' &&
        !allowUnauthenticatedRequest('webhook', request.ip, WEBHOOK_MAX_PER_MINUTE)
      ) {
        return reply.code(429).send({ error: 'Too many webhook requests' });
      }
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
      req.url.split('?')[0].startsWith('/health') ||
      req.url.split('?')[0] === '/webhook' ||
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
          title: 'WhatsApp Cloud API',
          description: 'REST API for WhatsApp messaging via Meta Cloud API',
          version: '1.0.0',
        },
        servers: [{ url: `http://localhost:${config.server.port}`, description: 'Development' }],
        tags: [
          { name: 'Health', description: 'Health check endpoints' },
          { name: 'Webhook', description: 'Meta webhook endpoints' },
          { name: 'Messaging', description: 'Text messaging, reactions, typing' },
          { name: 'Media', description: 'Images, videos, documents, audio' },
          { name: 'Operations', description: 'Edit, delete messages' },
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

  // Validate Cloud API credentials
  app.log.info('Validating WhatsApp Cloud API credentials...');
  const isValid = await validateCloudApiCredentials();
  if (isValid) {
    setCloudApiReady(true);
    app.log.info('WhatsApp Cloud API credentials validated successfully');
  } else {
    app.log.warn(
      'Cloud API credentials could not be validated — API will start but report unhealthy. ' +
        'See warnings above for details.'
    );
  }

  // Register API routes
  await registerHealthRoutes(app);
  await registerConnectionRoutes(app);
  await registerWebhookRoutes(app);
  await registerMessagingRoutes(app);
  await registerMediaRoutes(app);
  await registerOperationsRoutes(app);
  if (config.metricsEnabled) await registerMetricsRoutes(app);

  // Sentry Fastify error handler — must be registered after all routes
  if (process.env.SENTRY_DSN_NODE) {
    Sentry.setupFastifyErrorHandler(app);
  }

  // Start server
  await app.listen({ port: config.server.port, host: config.server.host });

  app.log.info('='.repeat(60));
  app.log.info(
    `WhatsApp Cloud API listening on http://${config.server.host}:${config.server.port}`
  );
  if (config.docsEnabled) {
    app.log.info(`API Docs: http://localhost:${config.server.port}/docs`);
    app.log.info(`OpenAPI JSON: http://localhost:${config.server.port}/docs/json`);
  }
  app.log.info(`Webhook URL: http://localhost:${config.server.port}/webhook`);
  // The whitelist is read live from the AI API (services/live-whitelist.ts),
  // not from this client's env; it is logged when first fetched.
  app.log.info('User whitelist: read live from the AI API (GET /chat/whitelist)');
  app.log.info('='.repeat(60));

  // Graceful shutdown: stop accepting requests and let in-flight ones finish,
  // flush Sentry, then exit 0. Errors while closing are logged, never rethrown.
  for (const signal of ['SIGTERM', 'SIGINT'] as const) {
    process.on(signal, async () => {
      app.log.info({ signal }, 'Received shutdown signal, shutting down gracefully...');
      try {
        await app.close();
      } catch (err) {
        app.log.error({ err }, 'Error during graceful shutdown');
      }
      await Sentry.close(2000);
      process.exit(0);
    });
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
