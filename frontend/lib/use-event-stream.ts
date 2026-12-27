"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { diagnosticsApi, type DiagnosticEvent } from "./api/resources";
import { capEvents } from "./diagnostics-view";
import { reconnectDelayMs, shouldReconnect } from "./sse-backoff";

/** Connection state of the diagnostics SSE timeline.
 *
 * `connecting` covers both the first connect and a transient browser retry;
 * `live` means the stream produced a `ready`/`diagnostic` frame;
 * `closed` means the effect intentionally tore the subscription down (unmount
 * or `enabled` going false);
 * `error` means the server permanently closed the stream and our bounded
 * backoff retries are exhausted — the UI must surface this and offer a retry,
 * never spin in "connecting" forever. */
export type StreamState = "connecting" | "live" | "closed" | "error";

/** Subscribes to the tenant-scoped diagnostics SSE timeline.
 *
 * Uses the browser EventSource against the same-origin `/backend/voice/*`
 * proxy (see proxy.ts), which injects the workspace credential server-side —
 * the key never reaches this client. For a permanent server-side close
 * (readyState CLOSED) we schedule bounded exponential-backoff retries using
 * `sse-backoff` and stop with an honest `error` state. Every subscription owns
 * an AbortController for its listeners and a tracked EventSource that the
 * teardown closes, so neither the handler set nor the socket can leak.
 */
export function useEventStream(tenantId: string, enabled = true) {
  const [events, setEvents] = useState<DiagnosticEvent[]>([]);
  const [state, setState] = useState<StreamState>("connecting");
  // Bumping `nonce` tears the whole subscription down and starts a fresh one.
  // retry() only bumps it; the effect owns every other lifecycle detail.
  const [nonce, setNonce] = useState(0);

  const controllerRef = useRef<AbortController | null>(null);
  const sourceRef = useRef<EventSource | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (!enabled || typeof EventSource === "undefined") return;

    let disposed = false;
    let attempts = 0;

    function clearTimer() {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    }

    // Detaches the listener set (AbortController) AND closes the socket so a
    // retried stream never leaves a dangling EventSource or duplicate handler.
    function teardownCurrent() {
      clearTimer();
      if (sourceRef.current) {
        try {
          sourceRef.current.close();
        } catch {
          /* already closed */
        }
        sourceRef.current = null;
      }
      if (controllerRef.current) {
        controllerRef.current.abort();
        controllerRef.current = null;
      }
    }

    function connect() {
      if (disposed) return;
      teardownCurrent();

      const controller = new AbortController();
      controllerRef.current = controller;

      const source = new EventSource(diagnosticsApi.eventStreamUrl(tenantId));
      sourceRef.current = source;

      const ready = () => {
        if (disposed) return;
        attempts = 0;
        setState("live");
      };
      const message = (raw: MessageEvent<string>) => {
        if (disposed) return;
        setState("live");
        try {
          const event = JSON.parse(raw.data) as DiagnosticEvent;
          setEvents((prev) => capEvents([...prev, event]));
        } catch {
          /* a malformed frame must never break the timeline */
        }
      };
      const fail = () => {
        if (disposed) return;
        if (source.readyState === EventSource.CLOSED) {
          // Browser will not auto-retry a CLOSED stream. Bounded backoff only.
          teardownCurrent();
          attempts += 1;
          if (shouldReconnect(attempts)) {
            setState("connecting");
            timerRef.current = setTimeout(connect, reconnectDelayMs(attempts));
          } else {
            setState("error");
          }
        } else {
          // CONNECTING/OPEN: EventSource is already retrying on its own.
          setState("connecting");
        }
      };

      source.addEventListener("ready", ready, { signal: controller.signal });
      source.addEventListener("diagnostic", message as EventListener, {
        signal: controller.signal,
      });
      source.addEventListener("error", fail, { signal: controller.signal });
    }

    connect();

    return () => {
      disposed = true;
      teardownCurrent();
      setState("closed");
    };
  }, [tenantId, enabled, nonce]);

  const retry = useCallback(() => {
    setNonce((value) => value + 1);
  }, []);

  return {
    events,
    state,
    clear: () => setEvents([]),
    retry,
  };
}
