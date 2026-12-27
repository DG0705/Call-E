/** Presentation + polling helpers for knowledge document lifecycle states.
 *
 * Pure (no React) so it runs under `node --test`. The knowledge-service stores
 * exactly four statuses (`uploaded`, `processing`, `ready`, `failed`); this
 * module keeps them distinct in the UI instead of collapsing everything that is
 * not ready/failed into one "in-progress" blob, and decides which documents are
 * still worth polling.
 */
export type DocumentStatus = "uploaded" | "processing" | "ready" | "failed";

export interface DocumentStatusView {
  /** Tone key consumed by the shared <Badge> component. */
  badgeStatus: string;
  /** Human label shown to the user. */
  label: string;
  /** Terminal states need no further polling. */
  terminal: boolean;
}

/** A document still waiting to be indexed. Only these get polled until they
 * reach a terminal state; unknown statuses are not polled (we show them as-is
 * rather than spinning forever). */
export function isPendingDocumentStatus(status: string): boolean {
  return status === "uploaded" || status === "processing";
}

export function documentStatusView(status: string): DocumentStatusView {
  switch (status) {
    case "ready":
      return { badgeStatus: "completed", label: "Ready", terminal: true };
    case "failed":
      return { badgeStatus: "failed", label: "Failed", terminal: true };
    case "processing":
      return { badgeStatus: "in-progress", label: "Processing", terminal: false };
    case "uploaded":
      return {
        badgeStatus: "draft",
        label: "Uploaded · not indexed",
        terminal: false,
      };
    default:
      // Any status we do not know is never treated as ready — show it verbatim
      // and stop polling so a surprise value cannot drive an endless loop.
      return {
        badgeStatus: "draft",
        label: status ? status.toUpperCase() : "Unknown",
        terminal: true,
      };
  }
}
