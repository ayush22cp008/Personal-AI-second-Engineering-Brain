import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import HomePage from "./page";
import { normalizeMessage, requestTimeout, sendChat, validMessage, type Message, type Submission } from "../lib/conversations";
import { outboxKey, pollInterval, pollLimit } from "../lib/use-chat";

const uuid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const stamp = "2027-01-01T12:00:00Z";
const first = { id: uuid(1), created_at: stamp, updated_at: stamp, message_count: 0 };
const second = { ...first, id: uuid(2), message_count: 4 };
const intent = { conversation_id: first.id, idempotency_key: uuid(900), message: "Original text" };

function row(content: string, fields: Partial<Message> = {}): Message {
  return {
    id: uuid(101), role: "user", content, status: "COMPLETED", created_at: stamp,
    in_reply_to_message_id: null, idempotency_key: null, work_state: null,
    retry_eligible: false, failure: null, ...fields,
  };
}

function accepted(entry: Submission, fields: object = {}) {
  return Response.json({
    conversation_id: entry.conversation_id, message_id: uuid(101), idempotency_key: entry.idempotency_key,
    status: "PENDING", work_state: "QUEUED", retry_eligible: false, created_at: stamp, ...fields,
  }, { status: 202 });
}

function refusal(status: number, code: string, fields: object = {}) {
  return Response.json({
    error_code: code, message: "PRIVATE BODY", retryable: false, message_id: null,
    status: null, retry_eligible: null, failure: null, ...fields,
  }, { status });
}

function synthetic() {
  const state = { first: [] as Message[], second: [] as Message[] };
  const sends = vi.fn<(entry: Submission) => Promise<Response>>();
  const retries = vi.fn<(init: RequestInit) => Promise<Response>>();
  const history = vi.fn(async (conversationId: string, _signal?: AbortSignal | null) => {
    const item = conversationId === first.id ? first : second;
    return Response.json({ ...item, messages: item === first ? state.first : state.second });
  });
  const fetch = vi.fn<typeof globalThis.fetch>(async (input, init = {}) => {
    const url = new URL(String(input));
    if (url.pathname === "/api/v1/chat") return sends(JSON.parse(String(init.body)));
    if (url.pathname.endsWith("/retry")) return retries(init);
    if (url.search) return Response.json({ items: [first, second], limit: 20, offset: 0 });
    return history(url.pathname.split("/").at(-1)!, init.signal);
  });
  vi.stubGlobal("fetch", fetch);
  return { state, sends, retries, history, fetch };
}

async function open(label = "0 messages") {
  const nav = within(screen.getByRole("navigation", { name: "Conversations" }));
  const item = await nav.findByRole("button", { name: new RegExp(label) });
  fireEvent.click(item);
  return screen.getByRole("textbox", { name: "Message" });
}

function submit(text: string) {
  fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: text } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
}

beforeEach(() => sessionStorage.clear());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("chat lifecycle against the synthetic API", () => {
  it("validates Unicode code points and trim, preserving intentional newlines", () => {
    expect(normalizeMessage("\u0085  one\ntwo  ")).toBe("one\ntwo");
    expect(normalizeMessage("\ufeffword")).toBe("\ufeffword");
    expect(validMessage("🙂".repeat(4000))).toBe(true);
    expect(validMessage("🙂".repeat(4001))).toBe(false);
    for (const bad of ["", "abc\0def", "\ud800"]) expect(validMessage(bad)).toBe(false);
  });

  it("keeps drafts separate and keeps the composer accessible through mobile navigation", async () => {
    synthetic();
    render(<HomePage />);
    const input = await open();
    fireEvent.change(input, { target: { value: "First draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Show conversations" }));
    const other = await open("4 messages");
    expect(other).toHaveValue("");
    fireEvent.change(other, { target: { value: "Second draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Show conversations" }));
    expect(await open()).toHaveValue("First draft");
    expect(screen.getByRole("button", { name: "Show conversations" })).toHaveAttribute("aria-expanded", "false");
  });

  it("ignores IME Enter, Shift+Enter and auto-repeat, writes before POST, and issues distinct intentional keys", async () => {
    const api = synthetic();
    api.sends.mockImplementation(async (entry) => {
      expect(JSON.parse(sessionStorage.getItem(outboxKey)!)).toContainEqual(entry);
      const user = row(entry.message, { id: uuid(api.sends.mock.calls.length + 100), idempotency_key: entry.idempotency_key });
      api.state.first = [...api.state.first, user];
      return accepted(entry, { message_id: user.id });
    });
    render(<HomePage />);
    const input = await open();
    fireEvent.change(input, { target: { value: "  one\ntwo  " } });
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    fireEvent.keyDown(input, { key: "Enter", repeat: true });
    expect(api.sends).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.keyDown(input, { key: "Enter" });
    await screen.findByText("Send accepted.");
    expect(api.sends).toHaveBeenCalledTimes(1);
    expect(api.sends.mock.calls[0][0]).toEqual({
      conversation_id: first.id, idempotency_key: expect.any(String), message: "one\ntwo",
    });
    submit("one\ntwo");
    await waitFor(() => expect(api.sends).toHaveBeenCalledTimes(2));
    expect(api.sends.mock.calls[1][0].idempotency_key).not.toEqual(api.sends.mock.calls[0][0].idempotency_key);
  });

  it("preserves the draft and sends nothing if sessionStorage cannot write", async () => {
    const api = synthetic();
    render(<HomePage />);
    const input = await open();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("storage failure"); });
    submit("Preserve this draft");
    expect(input).toHaveValue("Preserve this draft");
    expect(await screen.findByRole("alert")).toHaveTextContent("outbox could not be saved");
    expect(api.sends).not.toHaveBeenCalled();
  });

  it("preserves a lost response across reload, waits for history and retransmits the exact tuple on click", async () => {
    const api = synthetic();
    api.sends.mockRejectedValueOnce(new Error("PRIVATE NETWORK DETAIL"));
    const mount = render(<HomePage />);
    await open();
    submit("  Original text  ");
    await screen.findByText(/Send outcome is unconfirmed/);
    const sent = api.sends.mock.calls[0][0];
    fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "Other draft" } });
    expect(JSON.parse(sessionStorage.getItem(outboxKey)!)).toEqual([sent]);
    mount.unmount();
    const user = row(sent.message, { idempotency_key: sent.idempotency_key });
    const reply = row("Stored answer", { id: uuid(102), role: "assistant", in_reply_to_message_id: user.id });
    api.sends.mockImplementationOnce(async () => {
      api.state.first = [user, reply];
      return Response.json({ user_message: user, assistant_message: reply });
    });
    render(<HomePage />);
    await open();
    const resend = await screen.findByRole("button", { name: "Resend same submission" });
    await waitFor(() => expect(resend).toBeEnabled());
    expect(api.sends).toHaveBeenCalledTimes(1);
    fireEvent.click(resend);
    expect(await screen.findByText("Stored answer")).toBeInTheDocument();
    expect(screen.getAllByText("Original text")).toHaveLength(1);
    expect(screen.getByRole("link", { name: "View original message" })).toHaveAttribute("href", `#message-${user.id}`);
    expect(api.sends.mock.calls[1][0]).toEqual(sent);
    expect(sessionStorage.getItem(outboxKey)).toBeNull();
  });

  it("rehydrates a matching durable row without any retransmission", async () => {
    const api = synthetic();
    sessionStorage.setItem(outboxKey, JSON.stringify([intent]));
    api.state.first = [row(intent.message, { idempotency_key: intent.idempotency_key })];
    render(<HomePage />);
    await open();
    await waitFor(() => expect(sessionStorage.getItem(outboxKey)).toBeNull());
    expect(screen.getAllByText(intent.message)).toHaveLength(1);
    expect(api.sends).not.toHaveBeenCalled();
  });

  it.each([
    [429, "QUEUE_FULL", "queue is full"],
    [409, "IDEMPOTENCY_CONFLICT", "key conflicts"],
    [422, "INVALID_REQUEST", "rejected the request"],
    [404, "CONVERSATION_NOT_FOUND", "conversation is unavailable"],
    [503, "WORKERS_UNAVAILABLE", "workers are temporarily unavailable"],
  ])("safely reports proven %s refusal and requires explicit abandonment", async (status, code, note) => {
    const api = synthetic();
    api.sends.mockResolvedValueOnce(refusal(status, code));
    render(<HomePage />);
    const input = await open();
    submit("Retain me");
    expect(await screen.findByText(new RegExp(note))).toBeInTheDocument();
    expect(sessionStorage.getItem(outboxKey)).toContain("Retain me");
    expect(screen.queryByText("PRIVATE BODY")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Abandon submission" }));
    expect(sessionStorage.getItem(outboxKey)).toBeNull();
    expect(input).toHaveValue("Retain me");
  });

  it.each(["non-JSON", "5xx", "abort", "mismatched identity", "unknown commit"])(
    "preserves the outbox after %s", async (scenario) => {
      const api = synthetic();
      api.sends.mockImplementation(async (entry) => {
        if (scenario === "abort") throw new DOMException("PRIVATE DETAIL", "AbortError");
        if (scenario === "non-JSON") return new Response("PRIVATE DETAIL", { status: 202 });
        if (scenario === "mismatched identity") return accepted(entry, { conversation_id: second.id });
        return refusal(scenario === "5xx" ? 500 : 503,
          scenario === "5xx" ? "DATABASE_ERROR" : "SUBMISSION_OUTCOME_UNKNOWN");
      });
      render(<HomePage />);
      await open();
      submit("Uncertain message");
      await screen.findByText(/Send outcome is unconfirmed/);
      expect(JSON.parse(sessionStorage.getItem(outboxKey)!)).toEqual([api.sends.mock.calls[0][0]]);
      expect(screen.queryByRole("button", { name: "Abandon submission" })).not.toBeInTheDocument();
      expect(screen.queryByText(/PRIVATE/)).not.toBeInTheDocument();
    },
  );

  it("times out a hung POST and aborts its Fetch signal", async () => {
    vi.useFakeTimers();
    const api = synthetic();
    api.sends.mockReturnValueOnce(new Promise(() => {}));
    const result = sendChat(intent);
    await vi.advanceTimersByTimeAsync(requestTimeout);
    expect(await result).toMatchObject({ kind: "unknown" });
    expect(api.fetch.mock.calls[0][1]?.signal?.aborted).toBe(true);
  });

  it("renders a failed replay and posts explicit Retry once to the persisted ID using bodyless JSON", async () => {
    const api = synthetic();
    api.sends.mockImplementationOnce(async (entry) => {
      api.state.first = [row(entry.message, {
        idempotency_key: entry.idempotency_key, status: "FAILED", retry_eligible: true,
        failure: { code: "TIMEOUT", provider_retryable: false },
      })];
      return refusal(409, "SUBMISSION_FAILED", { message_id: uuid(101), status: "FAILED", retry_eligible: true });
    });
    let release!: (value: Response) => void;
    api.retries.mockReturnValueOnce(new Promise((resolve) => { release = resolve; }));
    render(<HomePage />);
    await open();
    submit("Will fail");
    expect(await screen.findByText(/Provider timed out/)).toBeInTheDocument();
    expect(sessionStorage.getItem(outboxKey)).toBeNull();
    expect(api.retries).not.toHaveBeenCalled();
    const retry = screen.getByRole("button", { name: "Retry" });
    fireEvent.click(retry);
    fireEvent.click(retry);
    expect(api.retries).toHaveBeenCalledTimes(1);
    expect(api.fetch).toHaveBeenCalledWith(`http://127.0.0.1:8000/api/v1/messages/${uuid(101)}/retry`, expect.objectContaining({
      credentials: "omit", method: "POST", headers: { "Content-Type": "application/json" }, body: undefined,
    }));
    const entry = api.sends.mock.calls[0][0];
    api.state.first = [row(entry.message, { idempotency_key: entry.idempotency_key, status: "PENDING", work_state: "QUEUED" })];
    await act(async () => release(accepted(entry)));
    expect(await screen.findByText("Queued")).toBeInTheDocument();
    expect(screen.getAllByText("Will fail")).toHaveLength(1);
  });

  it("offers stale recovery only from history and keeps the waiting row in order", async () => {
    const api = synthetic();
    const stale = row("Stale original", { status: "PROCESSING", work_state: "RECOVERY_REQUIRED", retry_eligible: true });
    const waiting = row("Waiting behind original", { id: uuid(102), status: "PENDING", work_state: "QUEUED" });
    api.state.first = [stale, waiting];
    api.retries.mockImplementationOnce(async () => {
      api.state.first = [{ ...stale, work_state: "RECOVERY_QUEUED", retry_eligible: false }, waiting];
      return accepted(intent, { idempotency_key: null, status: "PROCESSING", work_state: "RECOVERY_QUEUED" });
    });
    render(<HomePage />);
    await open();
    expect(await screen.findByText("Recovery required")).toBeInTheDocument();
    expect(api.retries).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Recovery queued")).toBeInTheDocument();
    const rows = within(screen.getByRole("list", { name: "Message history" })).getAllByRole("listitem");
    expect(rows.map((item) => item.id)).toEqual([`message-${stale.id}`, `message-${waiting.id}`]);
  });

  it("blocks an ambiguous Retry until a fresh history read succeeds and never automatically reposts", async () => {
    const api = synthetic();
    api.state.first = [row("Persisted failure", { status: "FAILED", retry_eligible: true })];
    let release!: (value: Response) => void;
    api.retries.mockImplementationOnce(async () => {
      api.history.mockReturnValueOnce(new Promise((resolve) => { release = resolve; }));
      throw new Error("lost");
    });
    render(<HomePage />);
    await open();
    const button = await screen.findByRole("button", { name: "Retry" });
    fireEvent.click(button);
    await screen.findByText(/Retry outcome is unconfirmed/);
    expect(button).toBeDisabled();
    expect(api.retries).toHaveBeenCalledTimes(1);
    await act(async () => release(Response.json({ ...first, messages: api.state.first })));
    await waitFor(() => expect(button).toBeEnabled());
    expect(api.retries).toHaveBeenCalledTimes(1);
  });

  it("polls sequentially to a bounded budget, then permits manual recheck", async () => {
    const api = synthetic();
    const running = row("Running message", { status: "PROCESSING", work_state: "RUNNING" });
    api.state.first = [running];
    render(<HomePage />);
    await screen.findByRole("button", { name: /0 messages/ });
    vi.useFakeTimers();
    let release!: (value: Response) => void;
    api.history.mockReturnValueOnce(new Promise((resolve) => { release = resolve; }));
    fireEvent.click(screen.getByRole("button", { name: /0 messages/ }));
    await act(async () => vi.advanceTimersByTimeAsync(3 * pollInterval));
    expect(api.history).toHaveBeenCalledTimes(1);
    await act(async () => release(Response.json({ ...first, messages: [running] })));
    for (let tick = 1; tick < pollLimit; tick++) {
      await act(async () => vi.advanceTimersByTimeAsync(pollInterval));
    }
    expect(screen.getByText(/Automatic checks paused/)).toBeInTheDocument();
    await act(async () => vi.advanceTimersByTimeAsync(3 * pollInterval));
    expect(api.history).toHaveBeenCalledTimes(pollLimit);
    api.state.first = [row("Completed message")];
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Recheck history" })));
    expect(screen.getByText("Completed message")).toBeInTheDocument();
  });

  it("does not apply an acknowledged send or delayed poll to a different conversation", async () => {
    const api = synthetic();
    let acknowledge!: (value: Response) => void;
    api.sends.mockReturnValueOnce(new Promise((resolve) => { acknowledge = resolve; }));
    api.state.second = [row("Other conversation")];
    render(<HomePage />);
    await open();
    submit("Original conversation");
    fireEvent.click(screen.getByRole("button", { name: "Show conversations" }));
    await open("4 messages");
    await screen.findByText("Other conversation");
    const entry = api.sends.mock.calls[0][0];
    api.state.first = [row(entry.message, { idempotency_key: entry.idempotency_key, status: "PENDING", work_state: "QUEUED" })];
    await act(async () => acknowledge(accepted(entry)));
    expect(screen.queryByText("Original conversation")).not.toBeInTheDocument();
    expect(screen.queryByText("Send accepted.")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show conversations" }));
    await open();
    expect(await screen.findByText("Original conversation")).toBeInTheDocument();
  });
});
