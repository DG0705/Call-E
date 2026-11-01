"use client";

import { useEffect, useRef, useState } from "react";

import { diagnosticsApi, type DiagnosticEvent } from "./api/resources";
import { capEvents } from "./diagnostics-view";

export type StreamState = "connecting" | "live" | "closed";

/** Subscribes to the tenant-scoped diagnostics SSE timeline.
 *
 * Uses the browser EventSource against the same-origin `/backend/voice/*`
 * proxy (see proxy.ts), which injects the workspace credential server-side —
 * the key never reaches this client. Reconnecting is the browser's job; we
 * only mirror connection state and bound the in-memory history.
 */
export function useEventStream(tenantId: string, enabled = true) {
  const [events, setEvents] = useState<DiagnosticEvent[]>([]);
  const [state, setState] = useState<StreamState>("connecting");
  const sourceRef = useRef<EventSource | null>(null);

  useEffect(() => {
    if (!enabled || typeof EventSource === "undefined") return;
    const source = new EventSource(diagnosticsApi.eventStreamUrl(tenantId));
    sourceRef.current = source;

    source.addEventListener("ready", () => setState("live"));
    source.addEventListener("diagnostic", (raw: MessageEvent<string>) => {
      setState("live");
      try {
        const event = JSON.parse(raw.data) as DiagnosticEvent;
        setEvents((prev) => capEvents([...prev, event]));
      } catch {
        /* a malformed frame must never break the timeline */
      }
    });
    source.onerror = () => setState("connecting");

    return () => {
      source.close();
      sourceRef.current = null;
      setState("closed");
    };
  }, [tenantId, enabled]);

  return { events, state, clear: () => setEvents([]) };
}
