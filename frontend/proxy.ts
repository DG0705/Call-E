import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

import { uploadRejection } from "./lib/upload-limits";

export function proxy(request: NextRequest) {
  if (request.method !== "POST") return NextResponse.next();
  const rejection = uploadRejection(request.headers);
  if (!rejection) return NextResponse.next();
  return NextResponse.json(rejection.body, {
    status: rejection.status,
    headers: { connection: "close" },
  });
}

export const config = {
  matcher: "/backend/knowledge/api/v1/knowledge/uploads",
};
