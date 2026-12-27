/** Pure classification of a failed telephony call from real record fields only.
 *
 * Kept free of React and `next/server` so it runs under `node --test` (the
 * frontend's only test harness), matching `diagnostics-view.ts`.
 *
 * The telephony model (`services/voice-service/.../telephony/models.py`)
 * overwrites `status` to `"failed"` via `_mark_failed` and keeps no dedicated
 * "did it connect" flag, so we cannot read the distinction off `status` alone.
 * Two fields on the persisted record do carry it:
 *
 *  - `metadata.session_id` is only ever written by `TelephonyService`
 *    `start_voice_session` AFTER the phone channel has been answered and a
 *    voice session opened (`service.py`); its presence therefore proves the
 *    call connected before it failed.
 *  - `error_code === "voice_session_unavailable"` is only set by that same
 *    post-answer step when session creation fails (`service.py`), i.e. the
 *    call connected but could not open its voice session.
 *
 * Any other failure code (notably `telephony_provider_error` raised from the
 * answer step with no session id) means the call never connected. When neither
 * signal is present we do NOT guess — we label the cause as unrecorded.
 */

import type { CallRecord } from "./api/resources";

/** Voice-service error code set when the phone channel answered but the voice
 * session could not open — a post-connection failure (`service.py`). */
const VOICE_SESSION_UNAVAILABLE = "voice_session_unavailable";

export type CallFailureStage = "before_connect" | "after_connect" | "unknown";

export interface CallFailurePresentation {
  stage: CallFailureStage;
  /** Label text for the badge. */
  label: string;
  /** Badge tone key understood by `components/ui.tsx`. */
  tone: "failed" | "error" | "draft";
  /** Plain-language explanation surfaced alongside the badge. */
  detail: string;
}

function hasOpenedSession(call: CallRecord): boolean {
  const sessionId = call.metadata?.session_id;
  return typeof sessionId === "string" && sessionId.length > 0;
}

/** True only when the record proves the call reached an answered/connected
 * state before failing. Never inferred from `status` (which is overwritten). */
export function connectedBeforeFailure(call: CallRecord): boolean {
  return hasOpenedSession(call) || call.error_code === VOICE_SESSION_UNAVAILABLE;
}

/** Classify one call for presentation. Returns null for any non-failed call so
 * the caller keeps rendering the plain status badge — this never converts a
 * non-failed call into a success label either. */
export function describeCallFailure(
  call: CallRecord,
): CallFailurePresentation | null {
  if (call.status !== "failed") return null;

  if (connectedBeforeFailure(call)) {
    return {
      stage: "after_connect",
      label: "FAILED AFTER CONNECTING",
      tone: "failed",
      detail:
        "The phone channel connected (a voice session was opened) before the call failed.",
    };
  }

  // Distinguish a recorded pre-connection failure from an unrecorded cause.
  if (call.error_code) {
    return {
      stage: "before_connect",
      label: "FAILED BEFORE CONNECTING",
      tone: "failed",
      detail:
        "The call never connected — it failed while ringing or during answering.",
    };
  }

  return {
    stage: "unknown",
    label: "FAILED (CAUSE NOT RECORDED)",
    tone: "error",
    detail:
      "The call failed but the backend record carries no connection state or error code to say whether it connected.",
  };
}
