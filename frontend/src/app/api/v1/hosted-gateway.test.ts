// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GET, POST, PUT, OPTIONS } from "./[...resource]/route";
import { createConversation, readConversation, retryMessage, sendChat, type Message } from "../../../lib/conversations";

const front = "https://chat.example.test";
const backend = "https://api.example.test";
const token = "synthetic-hosted-token-for-test-only-0000000000000";
const cid = "00000000-0000-4000-8000-000000000001";
const mid = "00000000-0000-4000-8000-000000000002";
const rid = "00000000-0000-4000-8000-000000000003";
const key = "00000000-0000-4000-8000-000000000004";
const timestamp = "2027-01-01T00:00:00Z";
const thread = { id: cid, created_at: timestamp, updated_at: timestamp };
const submission = { conversation_id: cid, idempotency_key: key, message: "Synthetic hosted test" };

function request(path: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers);
  if (!headers.has("Host")) headers.set("Host", "chat.example.test");
  return new Request(front + path, { ...init, headers });
}

function write(path: string, body?: string, headers: Record<string, string> = {}) {
  return request(path, {
    method: "POST", body,
    headers: { Origin: front, "Content-Type": "application/json", ...headers },
  });
}

function mockUpstream() {
  const upstream = vi.fn<typeof fetch>();
  vi.stubGlobal("fetch", upstream);
  return upstream;
}

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_APP_MODE", "hosted");
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", undefined);
  vi.stubEnv("FRONTEND_ORIGIN", front);
  vi.stubEnv("HOSTED_API_ORIGIN", backend);
  vi.stubEnv("HOSTED_GATEWAY_TOKEN", token);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("hosted gateway boundary", () => {
  it.each([
    ["HOSTED_GATEWAY_TOKEN", ""],
    ["HOSTED_GATEWAY_TOKEN", token + "\n"],
    ["FRONTEND_ORIGIN", front + "/"],
    ["HOSTED_API_ORIGIN", backend + "/prefix"],
    ["HOSTED_API_ORIGIN", "http://api.example.test"],
    ["HOSTED_API_ORIGIN", front],
    ["NEXT_PUBLIC_API_BASE_URL", backend],
    ["NEXT_PUBLIC_HOSTED_GATEWAY_TOKEN", token],
    ["NEXT_PUBLIC_APP_MODE", "invalid"],
  ])("fails closed for invalid %s", async (name, value) => {
    vi.stubEnv(name, value);
    const upstream = mockUpstream();
    const result = await GET(request("/api/v1/conversations"));
    expect(result.status).toBe(503);
    expect(await result.text()).not.toContain(token);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("keeps the gateway disabled and the browser on the loopback path in local mode", async () => {
    vi.stubEnv("NEXT_PUBLIC_APP_MODE", undefined);
    vi.stubEnv("HOSTED_API_ORIGIN", undefined);
    vi.stubEnv("HOSTED_GATEWAY_TOKEN", undefined);
    vi.stubEnv("VERCEL", undefined);
    const upstream = mockUpstream();
    expect((await GET(request("/api/v1/conversations"))).status).toBe(404);
    expect(upstream).not.toHaveBeenCalled();
    upstream.mockResolvedValueOnce(Response.json(thread, { status: 201 }));
    await expect(createConversation()).resolves.toEqual(thread);
    expect(upstream).toHaveBeenCalledWith("http://127.0.0.1:8000/api/v1/conversations",
      expect.objectContaining({ credentials: "omit" }));
  });

  it("denies wrong host and origin, including missing write origin and proxy header substitution", async () => {
    const upstream = mockUpstream();
    const denied = await Promise.all([
      GET(request("/api/v1/conversations", { headers: { Host: "other.example.test", "X-Forwarded-Host": "chat.example.test" } })),
      GET(request("/api/v1/conversations", { headers: { Origin: "https://other.example.test" } })),
      POST(write("/api/v1/chat", "{}", { Origin: "https://other.example.test" })),
      POST(request("/api/v1/chat", { method: "POST", body: "{}", headers: { "Content-Type": "application/json" } })),
    ]);
    expect(denied.map((response) => response.status)).toEqual([400, 403, 403, 403]);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("allowlists literal routes, methods, queries and JSON write bodies", async () => {
    const upstream = mockUpstream();
    const denied = await Promise.all([
      GET(request("/api/v1/docs")), GET(request("/api/v1/conversations/not-a-uuid")),
      GET(request("/api/v1/chat")), PUT(request("/api/v1/conversations", { method: "PUT" })),
      OPTIONS(request("/api/v1/conversations", { method: "OPTIONS" })),
      GET(request("/api/v1/conversations?upstream=https://other.example.test")),
      GET(request("/api/v1/conversations?limit=2&limit=1")),
      POST(write("/api/v1/chat", "{}", { "Content-Type": "text/plain" })),
      POST(write("/api/v1/chat", "{bad json}")),
      POST(write("/api/v1/chat", "x".repeat(65_537))),
      POST(write(`/api/v1/messages/${mid}/retry`, "{}")),
    ]);
    expect(denied.map((response) => response.status)).toEqual([404, 404, 405, 405, 405, 400, 400, 415, 422, 413, 422]);
    expect(denied.every((response) => response.headers.get("cache-control") === "no-store")).toBe(true);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("pins upstream and forwards only constructed headers, the query allowlist and unchanged body", async () => {
    const upstream = mockUpstream();
    upstream.mockResolvedValueOnce(Response.json({ items: [], limit: 20, offset: 0 }, {
      headers: { "Set-Cookie": "upstream-cookie", "X-Internal-Credential": token, "Cache-Control": "public" },
    }));
    const response = await GET(request("/api/v1/conversations?limit=20&offset=0", { headers: {
      Cookie: "browser-cookie", Authorization: "browser-auth", "X-Forwarded-For": "client-ip",
    } }));
    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(response.headers.has("set-cookie")).toBe(false);
    expect(response.headers.has("x-internal-credential")).toBe(false);
    const [url, init] = upstream.mock.calls[0];
    expect(url).toBe(backend + "/api/v1/conversations?limit=20&offset=0");
    expect(init).toMatchObject({ credentials: "omit", cache: "no-store", redirect: "error" });
    expect(Object.fromEntries(new Headers(init?.headers))).toEqual({
      accept: "application/json", authorization: `Bearer ${token}`,
    });
    const raw = JSON.stringify(submission, null, 1);
    upstream.mockResolvedValueOnce(Response.json({ ok: true }, { status: 202 }));
    await POST(write("/api/v1/chat", raw, { Authorization: "browser-auth", Cookie: "browser-cookie" }));
    expect(new TextDecoder().decode(upstream.mock.calls[1][1]?.body as Uint8Array)).toBe(raw);
    expect(Object.fromEntries(new Headers(upstream.mock.calls[1][1]?.headers))).toEqual({
      accept: "application/json", authorization: `Bearer ${token}`, "content-type": "application/json", origin: front,
    });
  });

  it("preserves known status and metadata, and strips raw upstream error details", async () => {
    const upstream = mockUpstream();
    upstream.mockResolvedValueOnce(Response.json({
      error_code: "SUBMISSION_FAILED", message: token, retryable: false, status: "FAILED",
      message_id: mid, retry_eligible: true, failure: { code: "TIMEOUT", provider_retryable: false, secret: token },
    }, { status: 409 })).mockResolvedValueOnce(new Response(token, { status: 500 }));
    const failed = await POST(write("/api/v1/chat", JSON.stringify(submission)));
    expect(failed.status).toBe(409);
    expect(await failed.json()).toEqual({
      error_code: "SUBMISSION_FAILED", message: "Submission failed. Use Retry to request another generation.",
      retryable: false, status: "FAILED", message_id: mid, retry_eligible: true,
      failure: { code: "TIMEOUT", provider_retryable: false },
    });
    const unexpected = await GET(request("/api/v1/conversations"));
    expect(unexpected.status).toBe(500);
    expect(await unexpected.text()).not.toContain(token);
  });

  it("bounds upstream requests and reports a safe uncertain timeout", async () => {
    vi.useFakeTimers();
    const upstream = mockUpstream().mockImplementation(async (_, init) => new Promise((_, reject) => {
      init?.signal?.addEventListener("abort", () => reject(new Error(token)), { once: true });
    }));
    const pending = GET(request("/api/v1/conversations"));
    await vi.advanceTimersByTimeAsync(8_000);
    const response = await pending;
    expect(upstream.mock.calls[0][1]?.signal?.aborted).toBe(true);
    expect(response.status).toBe(504);
    expect(await response.text()).not.toContain(token);
  });

  it("propagates browser cancellation to the upstream", async () => {
    const controller = new AbortController();
    const upstream = mockUpstream().mockImplementation(async (_, init) => new Promise((_, reject) => {
      init?.signal?.addEventListener("abort", () => reject(new Error(token)), { once: true });
    }));
    const pending = GET(request("/api/v1/conversations", { signal: controller.signal }));
    controller.abort();
    expect((await pending).status).toBe(499);
    expect(upstream.mock.calls[0][1]?.signal?.aborted).toBe(true);
  });

  it("runs the same-origin client through the gateway for a synthetic send, bodyless Retry and linked history", async () => {
    const accepted = {
      conversation_id: cid, message_id: mid, idempotency_key: key, created_at: timestamp,
      status: "PENDING", work_state: "QUEUED", retry_eligible: false,
    };
    const user: Message = {
      id: mid, role: "user", content: submission.message, created_at: timestamp, status: "COMPLETED",
      idempotency_key: key, in_reply_to_message_id: null, work_state: null, retry_eligible: false, failure: null,
    };
    const reply: Message = {
      ...user, id: rid, role: "assistant", content: "Synthetic reply", idempotency_key: null, in_reply_to_message_id: mid,
    };
    const upstream = vi.fn()
      .mockResolvedValueOnce(Response.json(thread, { status: 201 }))
      .mockResolvedValueOnce(Response.json(accepted, { status: 202 }))
      .mockResolvedValueOnce(Response.json(accepted, { status: 202 }))
      .mockResolvedValueOnce(Response.json({ ...thread, messages: [user, reply] }));
    vi.stubGlobal("fetch", vi.fn<typeof fetch>(async (input, init = {}) => {
      const url = String(input);
      if (url.startsWith(backend)) return upstream(url, init);
      expect(url).toMatch(/^\/api\/v1\//);
      expect(init.credentials).toBe("same-origin");
      const headers = new Headers(init.headers);
      if (init.method === "POST") headers.set("Origin", front);
      const incoming = request(url, { ...init, headers });
      return init.method === "POST" ? POST(incoming) : GET(incoming);
    }));
    expect(await createConversation()).toEqual(thread);
    expect(await sendChat(submission)).toEqual({ kind: "accepted", messageId: mid });
    expect(await retryMessage(cid, { ...user, status: "FAILED" })).toEqual({ kind: "accepted", messageId: mid });
    expect(upstream.mock.calls[2][0]).toBe(backend + `/api/v1/messages/${mid}/retry`);
    expect(upstream.mock.calls[2][1].body).toBeUndefined();
    expect(new Headers(upstream.mock.calls[2][1].headers).get("content-type")).toBe("application/json");
    expect((await readConversation(cid, new AbortController().signal)).messages).toEqual([user, reply]);
  });
});
