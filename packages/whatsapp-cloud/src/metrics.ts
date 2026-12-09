import { Counter, Histogram, Registry, collectDefaultMetrics } from 'prom-client';

/**
 * This process's own registry, so the metric set is independent of any other
 * prom-client user in the process and only these metrics are exposed.
 */
export const registry = new Registry();
collectDefaultMetrics({ register: registry });

export const messagesReceived = new Counter({
  name: 'whatsapp_messages_received_total',
  help: 'Incoming messages received, by content type and chat kind',
  labelNames: ['type', 'conversation_type'] as const,
  registers: [registry],
});

export const messagesSent = new Counter({
  name: 'whatsapp_messages_sent_total',
  help: 'Messages sent to users, by content type',
  labelNames: ['type'] as const,
  registers: [registry],
});

export const aiApiPollDuration = new Histogram({
  name: 'ai_api_poll_duration_seconds',
  help: 'Time spent polling the AI API for a reply, by outcome',
  labelNames: ['status'] as const,
  buckets: [0.5, 1, 2, 5, 10, 30, 60, 120],
  registers: [registry],
});
