/** Pure reconnect policy for the diagnostics SSE stream.
 *
 * Kept free of React and browser APIs so it runs under `node --test` (the
 * frontend's only test harness). `use-event-stream.ts` owns the EventSource
 * lifecycle; this module owns only the maths so the bounded-backoff rule can be
 * tested deterministically.
 */

/** Cap on automatic reconnect attempts after a permanently failed stream. The
 * browser's own EventSource auto-retry only covers transient drops; once the
 * server closes the stream for good we stop after this many backoff retries and
 * surface an honest `error` state instead of spinning forever. */
export const MAX_SSE_RECONNECT_ATTEMPTS = 5;

/** Base delay for the first reconnect, in milliseconds. */
export const SSE_BACKOFF_BASE_MS = 1_000;

/** Hard ceiling so exponential growth never schedules an absurd wait. */
export const SSE_BACKOFF_MAX_MS = 30_000;

/** Exponential backoff (base * 2^(attempt-1)), clamped to the ceiling.
 * `attempt` is 1-based; a non-positive attempt clamps to the base delay. */
export function reconnectDelayMs(
  attempt: number,
  baseMs = SSE_BACKOFF_BASE_MS,
  maxMs = SSE_BACKOFF_MAX_MS,
): number {
  if (!Number.isFinite(attempt) || attempt <= 1) return Math.min(baseMs, maxMs);
  const exponential = baseMs * 2 ** (Math.floor(attempt) - 1);
  return Math.min(exponential, maxMs);
}

/** True while another reconnect attempt is still allowed. */
export function shouldReconnect(attempt: number): boolean {
  return attempt <= MAX_SSE_RECONNECT_ATTEMPTS;
}
