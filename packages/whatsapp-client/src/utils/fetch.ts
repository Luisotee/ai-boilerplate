import { RequestTimeoutError } from '../errors/RequestTimeoutError.js';

/**
 * Fetch with an automatic timeout that covers the WHOLE exchange, body included.
 *
 * `fetch()` resolves as soon as the headers arrive, so clearing the abort timer
 * there (the old behaviour) left a stalled or slow-trickling body readable for
 * ever. Here the response body is wrapped in a stream that keeps the timer alive
 * until the last chunk, the reader stops, or the deadline aborts it (which
 * surfaces as a `RequestTimeoutError`, as a header timeout does).
 *
 * `maxBodyBytes` optionally caps the body: reading past it errors the stream
 * instead of buffering the whole thing into memory.
 */
export async function fetchWithTimeout(
  url: string,
  options: RequestInit = {},
  timeoutMs: number,
  maxBodyBytes?: number
): Promise<Response> {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
  // Never keep the process alive just for this deadline.
  timeoutId.unref?.();

  let response: Response;
  try {
    response = await fetch(url, {
      ...options,
      signal: controller.signal,
    });
  } catch (error) {
    clearTimeout(timeoutId);
    if (error instanceof Error && error.name === 'AbortError') {
      throw new RequestTimeoutError(url, timeoutMs);
    }
    throw error;
  }

  if (!response.body) {
    clearTimeout(timeoutId);
    return response;
  }

  const reader = response.body.getReader();
  let total = 0;
  const body = new ReadableStream<Uint8Array>({
    async pull(streamController) {
      try {
        const { done, value } = await reader.read();
        if (done) {
          clearTimeout(timeoutId);
          streamController.close();
          return;
        }
        total += value.byteLength;
        if (maxBodyBytes !== undefined && total > maxBodyBytes) {
          clearTimeout(timeoutId);
          await reader.cancel().catch(() => undefined);
          streamController.error(new Error(`Response body over ${maxBodyBytes} bytes`));
          return;
        }
        streamController.enqueue(value);
      } catch (error) {
        clearTimeout(timeoutId);
        if (error instanceof Error && error.name === 'AbortError') {
          streamController.error(new RequestTimeoutError(url, timeoutMs));
        } else {
          streamController.error(error);
        }
      }
    },
    cancel(reason) {
      clearTimeout(timeoutId);
      return reader.cancel(reason);
    },
  });

  return new Response(body, {
    status: response.status,
    statusText: response.statusText,
    headers: response.headers,
  });
}
