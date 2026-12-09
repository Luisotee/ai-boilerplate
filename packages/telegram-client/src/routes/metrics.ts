import type { FastifyInstance } from 'fastify';
import { registry } from '../metrics.js';

/** Prometheus scrape endpoint (only registered when METRICS_ENABLED=true). */
export async function registerMetricsRoutes(app: FastifyInstance) {
  app.get('/metrics', async (_request, reply) => {
    reply.header('Content-Type', registry.contentType).send(await registry.metrics());
  });
}
