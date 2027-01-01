import { randomUUID } from "node:crypto";
import { createServer } from "node:http";
import { pathToFileURL } from "node:url";

const origin = "http://127.0.0.1:3000";
const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
const now = () => new Date().toISOString();

export function syntheticApi() {
  const conversations = new Map();
  const submissions = new Map();
  const dropped = new Set();

  function respond(response, status, data) {
    response.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    response.end(JSON.stringify(data));
  }

  function error(response, status, code, fields = {}) {
    respond(response, status, {
      error_code: code, message: "Synthetic API error", retryable: false,
      message_id: null, status: null, retry_eligible: null, failure: null, ...fields,
    });
  }

  function accepted(response, thread, message) {
    respond(response, 202, {
      conversation_id: thread.id, message_id: message.id, idempotency_key: message.idempotency_key,
      status: message.status, work_state: message.work_state, retry_eligible: message.retry_eligible,
      created_at: message.created_at,
    });
  }

  function message(content, fields = {}) {
    return {
      id: randomUUID(), role: "user", content, status: "PENDING", created_at: now(),
      in_reply_to_message_id: null, idempotency_key: null, work_state: "QUEUED",
      retry_eligible: false, failure: null, ...fields,
    };
  }

  // Progress only the head. A stale head waits for explicit Retry before later work starts.
  function progress(thread) {
    const time = Date.now();
    const head = thread.queue[0];
    if (!head || head.nextAt > time || head.row.work_state === "RECOVERY_REQUIRED") return;
    if (head.row.work_state !== "RUNNING") {
      head.row.status = "PROCESSING";
      head.row.work_state = head.scenario === "Synthetic stale" ? "RECOVERY_REQUIRED" : "RUNNING";
      head.row.retry_eligible = head.row.work_state === "RECOVERY_REQUIRED";
      head.nextAt = time + 6_000;
      return;
    }
    head.row.work_state = null;
    if (head.scenario === "Synthetic fail") {
      head.row.status = "FAILED";
      head.row.retry_eligible = true;
      head.row.failure = { code: "TIMEOUT", provider_retryable: false };
    } else {
      head.row.status = "COMPLETED";
      thread.messages.push(message("Synthetic assistant reply.", {
        role: "assistant", status: "COMPLETED", work_state: null, in_reply_to_message_id: head.row.id,
      }));
    }
    thread.updated_at = now();
    thread.queue.shift();
    if (thread.queue[0]) thread.queue[0].nextAt = time + 4_000;
  }

  function metadata(thread) {
    const { id, created_at, updated_at } = thread;
    return { id, created_at, updated_at };
  }

  async function payload(request) {
    let body = "";
    for await (const chunk of request) {
      body += chunk;
      if (body.length > 70_000) throw new Error("body limit");
    }
    return JSON.parse(body);
  }

  async function route(request, response) {
    if (request.headers.host !== `127.0.0.1:${request.socket.localPort}`) {
      return error(response, 400, "INVALID_HOST");
    }
    const requestOrigin = request.headers.origin;
    if (requestOrigin && requestOrigin !== origin) return error(response, 403, "INVALID_ORIGIN");
    if (requestOrigin) {
      response.setHeader("Access-Control-Allow-Origin", origin);
      response.setHeader("Vary", "Origin");
    }
    if (request.method === "OPTIONS") {
      response.writeHead(204, {
        "Access-Control-Allow-Methods": "GET, POST", "Access-Control-Allow-Headers": "Content-Type",
      });
      return response.end();
    }
    if (request.method === "POST" && request.headers["content-type"] !== "application/json") {
      return error(response, 415, "INVALID_REQUEST");
    }
    const url = new URL(request.url, "http://127.0.0.1");
    const [, api, version, resource, item, action] = url.pathname.split("/");
    if (api !== "api" || version !== "v1") return error(response, 404, "MESSAGE_NOT_FOUND");

    if (resource === "conversations" && request.method === "GET" && !item) {
      const limit = Number(url.searchParams.get("limit") ?? 20);
      const offset = Number(url.searchParams.get("offset") ?? 0);
      const threads = [...conversations.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at));
      const items = threads.slice(offset, offset + limit).map((thread) =>
        ({ ...metadata(thread), message_count: thread.messages.filter((row) => row !== thread.hidden?.row ||
          thread.hidden.until <= Date.now()).length }));
      return respond(response, 200, { items, limit, offset });
    }
    if (resource === "conversations" && request.method === "POST" && !item) {
      const data = await payload(request);
      if (!data || Object.keys(data).length !== 0) return error(response, 422, "INVALID_REQUEST");
      const thread = { id: randomUUID(), created_at: now(), updated_at: now(), messages: [], queue: [] };
      conversations.set(thread.id, thread);
      return respond(response, 201, metadata(thread));
    }
    if (resource === "conversations" && request.method === "GET" && item && !action) {
      const thread = conversations.get(item);
      if (!thread) return error(response, 404, "CONVERSATION_NOT_FOUND");
      progress(thread);
      const messages = thread.hidden?.until > Date.now()
        ? thread.messages.filter((row) => row !== thread.hidden.row) : thread.messages;
      return respond(response, 200, { ...metadata(thread), messages });
    }
    if (resource === "chat" && request.method === "POST" && !item) {
      const data = await payload(request);
      if (!data || Object.keys(data).length !== 3 || !uuid.test(data.idempotency_key) ||
        !uuid.test(data.conversation_id) || typeof data.message !== "string" ||
        !data.message || data.message.includes("\0") || Array.from(data.message).length > 4000) {
        return error(response, 422, "INVALID_REQUEST");
      }
      const thread = conversations.get(data.conversation_id);
      if (!thread) return error(response, 404, "CONVERSATION_NOT_FOUND");
      const existing = submissions.get(data.idempotency_key);
      if (existing) {
        if (existing.thread !== thread || existing.row.content !== data.message) {
          return error(response, 409, "IDEMPOTENCY_CONFLICT");
        }
        if (existing.row.status === "COMPLETED") {
          const reply = thread.messages.find((row) => row.in_reply_to_message_id === existing.row.id);
          return respond(response, 200, { user_message: existing.row, assistant_message: reply });
        }
        if (existing.row.status === "FAILED") return error(response, 409, "SUBMISSION_FAILED", {
          message_id: existing.row.id, status: "FAILED", retry_eligible: true, failure: existing.row.failure,
        });
        return accepted(response, thread, existing.row);
      }
      if (data.message === "Synthetic loss before acceptance" && !dropped.has(data.idempotency_key)) {
        dropped.add(data.idempotency_key);
        return response.destroy();
      }
      if (thread.queue.filter((job) => job.row.status === "PENDING").length >= 5) {
        return error(response, 429, "QUEUE_FULL");
      }
      const row = message(data.message, { idempotency_key: data.idempotency_key });
      const job = { row, thread, scenario: data.message, nextAt: Date.now() + 4_000 };
      submissions.set(data.idempotency_key, job);
      thread.messages.push(row);
      thread.queue.push(job);
      thread.updated_at = now();
      if (data.message === "Synthetic loss after acceptance") {
        thread.hidden = { row, until: Date.now() + 6_000 };
        return response.destroy();
      }
      return accepted(response, thread, row);
    }
    if (resource === "messages" && action === "retry" && request.method === "POST") {
      const job = [...submissions.values()].find((entry) => entry.row.id === item);
      if (!job) return error(response, 404, "MESSAGE_NOT_FOUND");
      const { thread, row } = job;
      if (row.work_state === "QUEUED" || row.work_state === "RECOVERY_QUEUED") {
        return accepted(response, thread, row);
      }
      if (!row.retry_eligible) return error(response, 409, "MESSAGE_STATE_CONFLICT");
      if (row.status === "FAILED") {
        if (thread.queue.filter((entry) => entry.row.status === "PENDING").length >= 5) {
          return error(response, 429, "QUEUE_FULL");
        }
        row.status = "PENDING";
        row.work_state = "QUEUED";
        thread.queue.push(job);
      } else {
        row.work_state = "RECOVERY_QUEUED";
      }
      row.retry_eligible = false;
      row.failure = null;
      job.scenario = "";
      job.nextAt = Date.now() + 4_000;
      return accepted(response, thread, row);
    }
    return error(response, 404, "MESSAGE_NOT_FOUND");
  }

  return createServer((request, response) => {
    void route(request, response).catch(() => {
      if (!response.headersSent && !response.destroyed) error(response, 422, "INVALID_REQUEST");
      else response.destroy();
    });
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const server = syntheticApi();
  server.on("error", () => {
    console.error("Could not start the synthetic API on 127.0.0.1:8000. Check that the port is free.");
    process.exitCode = 1;
  });
  server.listen(8000, "127.0.0.1", () => console.log("S5 synthetic API ready at http://127.0.0.1:8000"));
}
