import type { BotCommand } from 'grammy/types';
import { locale } from '../locale.js';
import { logger } from '../logger.js';

interface CommandEntry {
  command: string;
  description: string;
}

/**
 * The list shown in Telegram's command menu: the locale's entries, with
 * `TELEGRAM_COMMANDS_JSON` (a JSON array of `{command, description}`) merged on
 * top by command name. The sync is best-effort: a failure is logged and never
 * stops the bot from serving.
 */
export function buildCommandMenu(): BotCommand[] {
  const merged = new Map<string, CommandEntry>();
  for (const entry of locale.commandMenu) merged.set(entry.command, entry);

  const raw = process.env.TELEGRAM_COMMANDS_JSON;
  if (raw && raw.trim()) {
    try {
      const parsed: unknown = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        for (const item of parsed) {
          if (
            item &&
            typeof item === 'object' &&
            typeof (item as CommandEntry).command === 'string' &&
            typeof (item as CommandEntry).description === 'string'
          ) {
            const entry = item as CommandEntry;
            merged.set(entry.command.replace(/^\//, ''), {
              command: entry.command.replace(/^\//, ''),
              description: entry.description,
            });
          }
        }
      } else {
        logger.warn('TELEGRAM_COMMANDS_JSON is not a JSON array; ignoring it');
      }
    } catch (error) {
      logger.warn({ error }, 'TELEGRAM_COMMANDS_JSON is not valid JSON; ignoring it');
    }
  }

  return [...merged.values()];
}
