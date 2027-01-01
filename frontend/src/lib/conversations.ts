export type Conversation = { id: string; created_at: string; updated_at: string };
export type ConversationMetadata = Conversation & { message_count: number };
export type ConversationPage = { items: ConversationMetadata[]; limit: number; offset: number };
export type Message = {
  id: string;
  role: "user" | "assistant";
  content: string;
  status: "PENDING" | "PROCESSING" | "COMPLETED" | "FAILED";
  created_at: string;
  in_reply_to_message_id: string | null;
  idempotency_key: string | null;
  work_state: "QUEUED" | "RUNNING" | "RECOVERY_REQUIRED" | "RECOVERY_QUEUED" | null;
  retry_eligible: boolean;
  failure: { code: string; provider_retryable: boolean } | null;
};
export type ConversationHistory = Conversation & { messages: Message[] };
export type Submission = { conversation_id: string; idempotency_key: string; message: string };

const path = "/api/v1/conversations";
const localApi = "http://127.0.0.1:8000";
const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
const jsonHeaders = { "Content-Type": "application/json" };
export const requestTimeout = 12_000;

export function normalizeMessage(text: string) {
  // Unicode White_Space matches the server's trim, including NEL and excluding BOM.
  return text.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, "");
}

export function validMessage(text: string) {
  return text.length > 0 && !text.includes("\0") && !/[\uD800-\uDFFF]/u.test(text) &&
    Array.from(text).length <= 4000;
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

export function id(value: unknown): value is string {
  return typeof value === "string" && uuid.test(value);
}

function timestamp(value: unknown): value is string {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function conversation(value: unknown): value is Conversation {
  return record(value) && id(value.id) && timestamp(value.created_at) && timestamp(value.updated_at);
}

function metadata(value: unknown): value is ConversationMetadata {
  return record(value) && nonnegativeInteger(value.message_count) && conversation(value);
}

function nonnegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function message(value: unknown): value is Message {
  return record(value) && id(value.id) && (value.role === "user" || value.role === "assistant") &&
    typeof value.content === "string" && timestamp(value.created_at) &&
    typeof value.status === "string" && ["PENDING", "PROCESSING", "COMPLETED", "FAILED"].includes(value.status) &&
    (value.in_reply_to_message_id === null || id(value.in_reply_to_message_id)) &&
    (value.idempotency_key === null || id(value.idempotency_key)) &&
    (value.work_state === null ||
      (typeof value.work_state === "string" && ["QUEUED", "RUNNING", "RECOVERY_REQUIRED", "RECOVERY_QUEUED"].includes(value.work_state))) &&
    typeof value.retry_eligible === "boolean" &&
    (value.failure === null || (record(value.failure) && typeof value.failure.code === "string" &&
      typeof value.failure.provider_retryable === "boolean"));
}

async function request<T>(
  resource: string,
  validate: (value: unknown) => value is T,
  init: RequestInit,
): Promise<T> {
  const response = await apiFetch(resource, init);
  if (!response.ok) {
    if (response.status === 404) throw new Error("That conversation is unavailable.");
    if (response.status === 503) throw new Error("The local API is temporarily unavailable.");
    throw new Error("The local API could not complete the request.");
  }

  let data: unknown;
  try {
    data = await response.json();
  } catch {
    throw new Error("The local API returned an unreadable response.");
  }
  if (!validate(data)) throw new Error("The local API returned an unexpected response.");
  return data;
}

function clientTarget() {
  const mode = process.env.NEXT_PUBLIC_APP_MODE ?? "local";
  const apiBase = process.env.NEXT_PUBLIC_API_BASE_URL ?? localApi;
  if (mode === "local" && apiBase === localApi) return { base: localApi, credentials: "omit" } as const;
  if (mode === "hosted" && process.env.NEXT_PUBLIC_API_BASE_URL === undefined) {
    return { base: "", credentials: "same-origin" } as const;
  }
  throw new Error("Check the frontend API configuration.");
}

async function apiFetch(resource: string, init: RequestInit) {
  const target = clientTarget();
  try {
    return await fetch(target.base + resource, {
      ...init,
      credentials: target.credentials,
      redirect: "error",
      cache: "no-store",
    });
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new Error(target.base ? "Could not reach the local API. Check that it is running."
      : "Could not reach the chat API.");
  }

}

export function listConversations(limit: number, offset: number, signal: AbortSignal) {
  return request(
    `${path}?limit=${limit}&offset=${offset}`,
    (value): value is ConversationPage => record(value) && value.limit === limit &&
      value.offset === offset && Array.isArray(value.items) &&
      value.items.length <= limit && value.items.every(metadata),
    { signal },
  );
}

export function readConversation(conversationId: string, signal: AbortSignal) {
  if (!id(conversationId)) throw new Error("Invalid conversation ID.");
  return request(
    `${path}/${conversationId}`,
    (value): value is ConversationHistory => record(value) && value.id === conversationId &&
      Array.isArray(value.messages) && value.messages.every(message) &&
      new Set(value.messages.map((row) => row.id)).size === value.messages.length && conversation(value),
    { signal },
  );
}

export function createConversation() {
  return request(path, conversation, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
}

export async function withDeadline<T>(
  operation: (signal: AbortSignal) => Promise<T>,
  parent?: AbortSignal,
): Promise<T> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  const timeout = setTimeout(abort, requestTimeout);
  parent?.addEventListener("abort", abort, { once: true });
  if (parent?.aborted) abort();
  try {
    if (controller.signal.aborted) throw new Error("Request interrupted.");
    return await Promise.race([
      operation(controller.signal),
      new Promise<never>((_, reject) => {
        controller.signal.addEventListener("abort", () => reject(new Error("Request interrupted.")), { once: true });
      }),
    ]);
  } finally {
    clearTimeout(timeout);
    parent?.removeEventListener("abort", abort);
  }
}

type Receipt = { kind: "accepted" | "completed" | "failed"; messageId: string };
type Refusal = { kind: "refused"; notice: string };
export type MutationResult = Receipt | Refusal | { kind: "unknown"; notice: string };

const refusals: Record<number, Record<string, string>> = {
  404: { CONVERSATION_NOT_FOUND: "This conversation is unavailable.", MESSAGE_NOT_FOUND: "This message is unavailable." },
  409: {
    IDEMPOTENCY_CONFLICT: "The submission key conflicts with an existing request.",
    MESSAGE_STATE_CONFLICT: "This message cannot be retried in its current state.",
  },
  422: { INVALID_REQUEST: "The local API rejected the request as invalid." },
  429: { QUEUE_FULL: "The conversation queue is full. Try again after work finishes." },
  503: { WORKERS_UNAVAILABLE: "Generation workers are temporarily unavailable." },
};

async function mutate(
  conversationId: string,
  key: string | null,
  submission: Submission | null,
  retryId: string | null,
): Promise<MutationResult> {
  const unknown: MutationResult = {
    kind: "unknown",
    notice: retryId
      ? "Retry outcome is unconfirmed. Recheck history before another Retry."
      : "Send outcome is unconfirmed. Recheck history before resending with the same key.",
  };
  if (!id(conversationId) || (retryId ? !id(retryId) : !id(key))) return unknown;
  try {
    clientTarget();
  } catch {
    return { kind: "refused", notice: "Check the frontend API configuration." };
  }
  try {
    return await withDeadline(async (signal): Promise<MutationResult> => {
      const response = await apiFetch(retryId ? `/api/v1/messages/${retryId}/retry` : "/api/v1/chat", {
        method: "POST",
        headers: jsonHeaders,
        body: submission ? JSON.stringify(submission) : undefined,
        signal,
      });
      const data: unknown = await response.json();
      if (!record(data)) return unknown;

      if (response.status === 202) {
        const compatibleState =
          (data.status === "PENDING" && data.work_state === "QUEUED" && data.retry_eligible === false) ||
          (data.status === "PROCESSING" && (
            (["RUNNING", "RECOVERY_QUEUED"].includes(String(data.work_state)) && data.retry_eligible === false) ||
            (data.work_state === "RECOVERY_REQUIRED" && data.retry_eligible === true)
          ));
        if (data.conversation_id === conversationId && data.idempotency_key === key &&
          id(data.message_id) && (!retryId || data.message_id === retryId) &&
          timestamp(data.created_at) && compatibleState) {
          return { kind: "accepted", messageId: data.message_id };
        }
      }
      if (response.status === 200 && submission) {
        const user = data.user_message;
        const reply = data.assistant_message;
        if (record(user) && record(reply) && id(user.id) && id(reply.id) && user.id !== reply.id &&
          user.role === "user" && reply.role === "assistant" &&
          user.status === "COMPLETED" && reply.status === "COMPLETED" &&
          user.content === submission.message && typeof reply.content === "string" &&
          timestamp(user.created_at) && timestamp(reply.created_at) && reply.in_reply_to_message_id === user.id) {
          return { kind: "completed", messageId: user.id };
        }
      }
      if (typeof data.error_code !== "string" || typeof data.retryable !== "boolean" ||
        typeof data.message !== "string") return unknown;
      if (response.status === 409 && submission && data.error_code === "SUBMISSION_FAILED" &&
        data.status === "FAILED" && data.retry_eligible === true && id(data.message_id) &&
        (data.failure === null || (record(data.failure) && typeof data.failure.code === "string" &&
          typeof data.failure.provider_retryable === "boolean"))) {
        return { kind: "failed", messageId: data.message_id };
      }
      const notice = refusals[response.status]?.[data.error_code];
      if (typeof notice === "string") return { kind: "refused", notice };
      if (response.status === 503 && data.error_code === "DATABASE_UNAVAILABLE") {
        return { ...unknown, notice: "The local database is unavailable. The outcome is unconfirmed. Recheck history." };
      }
      return unknown;
    });
  } catch {
    return unknown;
  }
}

export function sendChat(submission: Submission) {
  return mutate(submission.conversation_id, submission.idempotency_key, submission, null);
}

export function retryMessage(conversationId: string, message: Message) {
  return mutate(conversationId, message.idempotency_key, null, message.id);
}
