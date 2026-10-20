/** Per-file upload ceiling, shared with knowledge-service (50 MiB default). */
export const KNOWLEDGE_MAX_FILE_BYTES = Number(
  process.env.KNOWLEDGE_MAX_FILE_BYTES ?? 50 * 1024 * 1024,
);

/** Headroom for multipart boundaries/fields so a file at the limit is never truncated. */
export const MULTIPART_OVERHEAD_BYTES = 1024 * 1024;

/** Largest request body the same-origin proxy forwards to knowledge-service. */
export const MAX_UPLOAD_REQUEST_BYTES =
  KNOWLEDGE_MAX_FILE_BYTES + MULTIPART_OVERHEAD_BYTES;

export type UploadRejection = {
  status: 411 | 413;
  body: { error: { code: string; message: string } };
};

function limitLabel(bytes: number): string {
  return `${Math.round(bytes / (1024 * 1024))} MB`;
}

/**
 * Next truncates proxied bodies past `proxyClientMaxBodySize`, which leaves the
 * backend waiting for bytes that never arrive. Reject such requests up front.
 */
export function uploadRejection(headers: Headers): UploadRejection | null {
  const rawLength = headers.get("content-length");
  if (rawLength === null) {
    if (!headers.get("transfer-encoding")) return null;
    return {
      status: 411,
      body: {
        error: {
          code: "knowledge_upload_length_required",
          message:
            "Uploads through the workspace must declare Content-Length; chunked uploads are not supported.",
        },
      },
    };
  }
  const length = Number(rawLength);
  if (Number.isFinite(length) && length <= MAX_UPLOAD_REQUEST_BYTES) return null;
  return {
    status: 413,
    body: {
      error: {
        code: "knowledge_upload_too_large",
        message: `Upload exceeds the ${limitLabel(KNOWLEDGE_MAX_FILE_BYTES)} limit. Upload files one at a time, each under ${limitLabel(KNOWLEDGE_MAX_FILE_BYTES)}.`,
      },
    },
  };
}
