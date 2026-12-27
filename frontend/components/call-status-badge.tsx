"use client";

import { Badge } from "@/components/ui";
import { describeCallFailure } from "@/lib/call-failure";
import type { CallRecord } from "@/lib/api/resources";

/** Status badge for one telephony call record.
 *
 * For a failed call it distinguishes, from real record fields only, whether the
 * phone channel had connected before it failed (`FAILED AFTER CONNECTING`) or
 * never connected (`FAILED BEFORE CONNECTING`), and reports `FAILED (CAUSE NOT
 * RECORDED)` when the backend carries neither a session id nor an error code —
 * instead of one generic red badge. A non-failed call keeps its ordinary status
 * badge, and a failed call is never rendered as a success.
 *
 * Pass `showDetail` on the call detail page to surface the plain-language
 * explanation under the badge; list rows keep just the badge.
 */
export function CallStatusBadge({
  call,
  showDetail = false,
}: {
  call: CallRecord;
  showDetail?: boolean;
}) {
  const failure = describeCallFailure(call);
  if (!failure) return <Badge status={call.status} />;
  return (
    <span className="inline-flex flex-col items-start gap-1">
      <Badge status={failure.tone} label={failure.label} />
      {showDetail ? (
        <span className="text-xs text-ink-500">{failure.detail}</span>
      ) : null}
    </span>
  );
}
