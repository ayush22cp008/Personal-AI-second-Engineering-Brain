import { loadHostingConfig } from "../../../../lib/hosting-config";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";
export const maxDuration = 15;

const conversations = "/api/v1/conversations";
const chat = "/api/v1/chat";
const uuid = "[A-Fa-f0-9]{8}(?:-[A-Fa-f0-9]{4}){3}-[A-Fa-f0-9]{12}";
const uuidPattern = new RegExp(`^${uuid}$`);
const historyPath = new RegExp(`^${conversations}/${uuid}$`);
const retryPath = new RegExp(`^/api/v1/messages/${uuid}/retry$`);
const upstreamTimeout = 8_000;
const maxBodyBytes = 64 * 1024;
const responseHeaders = { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" };

const publicErrors: Record<number, Record<string, string>> = {
  404: {
    CONVERSATION_NOT_FOUND: "Conversation not found.",
    MESSAGE_NOT_FOUND: "Message not found.",
  },
  409: {
    IDEMPOTENCY_CONFLICT: "Submission key conflicts with an existing request.",
    SUBMISSION_FAILED: "Submission failed. Use Retry to request another generation.",
    MESSAGE_STATE_CONFLICT: "Message cannot be retried in its current state.",
  },
  422: { INVALID_REQUEST: "Invalid request." },
  429: { QUEUE_FULL: "Conversation queue is full." },
  500: { DATABASE_ERROR: "Database operation failed." },
  503: {
    WORKERS_UNAVAILABLE: "Generation workers are unavailable.",
    DATABASE_UNAVAILABLE: "Database unavailable.",
    SUBMISSION_OUTCOME_UNKNOWN: "Request outcome is unconfirmed. Recheck history.",
  },
};
const failureCodes = new Set([
  "CONFIGURATION_ERROR", "AUTH_ERROR", "INVALID_REQUEST", "RATE_LIMITED", "TIMEOUT",
  "TRANSIENT_FAILURE", "EMPTY_OUTPUT", "TRUNCATED_OUTPUT", "PROVIDER_ERROR",
]);
const messageStatuses = new Set(["PENDING", "PROCESSING", "COMPLETED", "FAILED"]);

function errorResponse(status: number, errorCode: string, message: string, headers?: Record<string, string>) {
  return Response.json({ error_code: errorCode, message, retryable: false }, {
    status, headers: { ...responseHeaders, ...headers },
  });
}

function methods(path: string) {
  if (path === conversations) return ["GET", "POST"];
  if (path === chat || retryPath.test(path)) return ["POST"];
  if (historyPath.test(path)) return ["GET"];
  return null;
}

function jsonType(value: string | null) {
  return value?.split(";", 1)[0].trim().toLowerCase() === "application/json";
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function bodyBytes(request: Request) {
  if (!request.body) return undefined;
  const reader = request.body.getReader();
  const chunks: Uint8Array<ArrayBufferLike>[] = [];
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > maxBodyBytes) {
        void reader.cancel().catch(() => {});
        return null;
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  if (!size) return undefined;
  const combined = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return combined;
}

async function publicResponse(upstream: Response) {
  const body: unknown = jsonType(upstream.headers.get("content-type"))
    ? await upstream.json().catch(() => null) : null;

  if (upstream.ok) {
    return record(body)
      ? Response.json(body, { status: upstream.status, headers: responseHeaders })
      : errorResponse(502, "GATEWAY_RESPONSE_INVALID", "The API returned an unexpected response. Recheck history.");
  }
  const code = record(body) && typeof body.error_code === "string" ? body.error_code : "";
  const known = publicErrors[upstream.status];
  if (!record(body) || !known || !Object.hasOwn(known, code) || typeof body.retryable !== "boolean") {
    return errorResponse(upstream.status, "GATEWAY_UPSTREAM_ERROR", "The API could not complete the request.");
  }

  const failure = body.failure;
  const safeFailure = record(failure) && typeof failure.code === "string" && failureCodes.has(failure.code) &&
    typeof failure.provider_retryable === "boolean"
    ? { code: failure.code, provider_retryable: failure.provider_retryable } : null;
  if (code === "SUBMISSION_FAILED" && (
    body.status !== "FAILED" || body.retry_eligible !== true ||
    !validUuid(body.message_id) || (failure !== null && !safeFailure)
  )) {
    return errorResponse(upstream.status, "GATEWAY_UPSTREAM_ERROR", "The API returned an unexpected response.");
  }
  return Response.json({
    error_code: code,
    message: known[code],
    retryable: body.retryable,
    message_id: validUuid(body.message_id) ? body.message_id : null,
    status: typeof body.status === "string" && messageStatuses.has(body.status) ? body.status : null,
    retry_eligible: typeof body.retry_eligible === "boolean" ? body.retry_eligible : null,
    failure: safeFailure,
  }, { status: upstream.status, headers: responseHeaders });
}

function validUuid(value: unknown) {
  return typeof value === "string" && value.length === 36 && uuidPattern.test(value);
}

async function forward(request: Request): Promise<Response> {
  let config;
  try {
    config = loadHostingConfig();
  } catch {
    return errorResponse(503, "GATEWAY_UNAVAILABLE", "The chat gateway is unavailable.");
  }
  if (config.mode !== "hosted") return errorResponse(404, "GATEWAY_NOT_FOUND", "Route not found.");
  const url = new URL(request.url);
  if (request.headers.get("host") !== config.frontend.host) {
    return errorResponse(400, "GATEWAY_HOST", "Invalid request host.");
  }
  const allowed = methods(url.pathname);
  if (!allowed) return errorResponse(404, "GATEWAY_NOT_FOUND", "Route not found.");
  if (!allowed.includes(request.method)) {
    return errorResponse(405, "GATEWAY_METHOD", "Method not allowed.", { Allow: allowed.join(", ") });
  }
  const origin = request.headers.get("origin");
  const write = request.method === "POST";
  if ((write || origin !== null) && origin !== config.frontend.origin) {
    return errorResponse(403, "GATEWAY_ORIGIN", "Request origin is not allowed.");
  }
  const keys = [...url.searchParams.keys()];
  if (url.search.length > 256 || new Set(keys).size !== keys.length ||
    keys.some((key) => key !== "limit" && key !== "offset") ||
    (keys.length > 0 && (url.pathname !== conversations || write))) {
    return errorResponse(400, "GATEWAY_QUERY", "Invalid query.");
  }

  const headers = new Headers({ Accept: "application/json", Authorization: `Bearer ${config.token}` });
  let body: Uint8Array<ArrayBuffer> | undefined;
  if (write) {
    if (!jsonType(request.headers.get("content-type"))) {
      return errorResponse(415, "GATEWAY_JSON", "Expected a JSON request.");
    }
    try {
      const bytes = await bodyBytes(request);
      if (bytes === null) return errorResponse(413, "GATEWAY_BODY_SIZE", "Request body is too large.");
      if (retryPath.test(url.pathname)) {
        if (bytes) return errorResponse(422, "INVALID_REQUEST", "Retry requires no request body.");
      } else {
        if (!bytes || !record(JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)))) {
          return errorResponse(422, "INVALID_REQUEST", "Expected a JSON object.");
        }
        body = bytes;
      }
    } catch {
      if (request.signal.aborted) return errorResponse(499, "GATEWAY_CANCELLED", "Request was cancelled.");
      return errorResponse(422, "INVALID_REQUEST", "Could not read the JSON request.");
    }
    headers.set("Content-Type", "application/json");
    headers.set("Origin", config.frontend.origin);
  }

  const deadline = new AbortController();
  const timeout = setTimeout(() => deadline.abort(), upstreamTimeout);
  try {
    const upstream = await fetch(config.upstream.origin + url.pathname + url.search, {
      method: request.method, headers, body, signal: AbortSignal.any([request.signal, deadline.signal]),
      redirect: "error", credentials: "omit", cache: "no-store",
    });
    const response = await publicResponse(upstream);
    // A timed-out response body is just as uncertain as a timed-out acknowledgement.
    if (deadline.signal.aborted) return errorResponse(504, "GATEWAY_TIMEOUT", "The API timed out. Recheck history.");
    if (request.signal.aborted) return errorResponse(499, "GATEWAY_CANCELLED", "Request was cancelled.");
    return response;
  } catch {
    if (request.signal.aborted) return errorResponse(499, "GATEWAY_CANCELLED", "Request was cancelled.");
    if (deadline.signal.aborted) return errorResponse(504, "GATEWAY_TIMEOUT", "The API timed out. Recheck history.");
    return errorResponse(502, "GATEWAY_UNAVAILABLE", "The API could not be reached. Recheck history.");
  } finally {
    clearTimeout(timeout);
  }
}

export { forward as GET, forward as POST, forward as HEAD, forward as OPTIONS,
  forward as PUT, forward as PATCH, forward as DELETE };
