import { test } from "node:test";
import assert from "node:assert/strict";

import {
  documentStatusView,
  isPendingDocumentStatus,
} from "../lib/knowledge-status.ts";

test("the four real statuses render as four distinct labels", () => {
  const labels = ["ready", "failed", "processing", "uploaded"].map(
    (status) => documentStatusView(status).label,
  );
  assert.deepEqual(labels, [
    "Ready",
    "Failed",
    "Processing",
    "Uploaded · not indexed",
  ]);
  // All four tones differ so uploaded never looks like processing.
  const tones = new Set(
    ["ready", "failed", "processing", "uploaded"].map(
      (status) => documentStatusView(status).badgeStatus,
    ),
  );
  assert.equal(tones.size, 4);
});

test("uploaded and processing are polled; ready/failed are terminal", () => {
  assert.equal(isPendingDocumentStatus("uploaded"), true);
  assert.equal(isPendingDocumentStatus("processing"), true);
  assert.equal(isPendingDocumentStatus("ready"), false);
  assert.equal(isPendingDocumentStatus("failed"), false);
});

test("an upload success is not reported as ready", () => {
  // "uploaded" (freshly stored, not yet indexed) must not read as ready.
  assert.notEqual(documentStatusView("uploaded").label, "Ready");
  assert.equal(documentStatusView("uploaded").terminal, false);
});

test("an unknown status is shown verbatim and never treated as ready", () => {
  const view = documentStatusView("quarantined");
  assert.equal(view.label, "QUARANTINED");
  assert.notEqual(view.badgeStatus, "completed");
  // Non-pending so a surprise value does not spin the poller.
  assert.equal(isPendingDocumentStatus("quarantined"), false);
  assert.equal(view.terminal, true);
});
