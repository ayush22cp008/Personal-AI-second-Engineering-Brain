import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import HomePage from "./page";
import type { Conversation, ConversationMetadata, Message } from "../lib/conversations";

const createdAt = "2027-01-01T12:00:00Z";

function conversation(number: number): ConversationMetadata {
  return {
    id: `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`,
    created_at: createdAt,
    updated_at: createdAt,
    message_count: number,
  };
}

function page(items: ConversationMetadata[], offset = 0) {
  return Response.json({ items, limit: 20, offset });
}

function history(item: Conversation, messages: Message[] = []) {
  return Response.json({ ...item, messages });
}

function mockFetch() {
  const fetch = vi.fn<typeof globalThis.fetch>();
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function list() {
  return within(screen.getByRole("navigation", { name: "Conversations" }));
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("conversation foundation", () => {
  it("opens metadata from the list and renders chronological history with reply links", async () => {
    const item = conversation(2);
    const user: Message = {
      id: conversation(100).id, role: "user", content: "First message", status: "COMPLETED",
      created_at: createdAt, in_reply_to_message_id: null, idempotency_key: null,
      work_state: null, retry_eligible: false, failure: null,
    };
    const reply: Message = {
      ...user, id: conversation(101).id, role: "assistant", content: "Second message",
      in_reply_to_message_id: user.id,
    };
    const fetch = mockFetch();
    fetch.mockResolvedValueOnce(page([item])).mockResolvedValueOnce(history(item, [user, reply]));
    render(<HomePage />);
    const row = await list().findByRole("button", { name: /2 messages/ });
    expect(screen.queryByText("First message")).not.toBeInTheDocument();
    fireEvent.click(row);
    expect(await screen.findByText("Second message")).toBeInTheDocument();
    const messages = within(screen.getByRole("list", { name: "Message history" })).getAllByRole("listitem");
    expect(messages[0]).toHaveTextContent("First message");
    expect(messages[1]).toHaveTextContent("Second message");
    expect(screen.getByRole("link", { name: "View original message" })).toHaveAttribute("href", `#message-${user.id}`);
    expect(row).toHaveAttribute("aria-current", "true");
  });

  it("creates a server-identified conversation using an empty JSON payload", async () => {
    const item = { ...conversation(2), message_count: 0 };
    const fetch = mockFetch();
    fetch.mockImplementation(async (input, init) => {
      if (init?.method === "POST") return Response.json(item, { status: 201 });
      if (String(input).endsWith(item.id)) return history(item);
      return page(fetch.mock.calls.some(([, request]) => request?.method === "POST") ? [item] : []);
    });
    render(<HomePage />);
    await screen.findByText("No conversations yet.");
    fireEvent.click(screen.getByRole("button", { name: "New conversation" }));
    expect(await screen.findByText("No messages in this conversation yet.")).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8000/api/v1/conversations", expect.objectContaining({
      method: "POST", body: "{}", credentials: "omit", headers: { "Content-Type": "application/json" },
    }));
  });

  it("does not select a malformed create response", async () => {
    mockFetch().mockResolvedValueOnce(page([])).mockResolvedValueOnce(Response.json({ id: "bad" }));
    render(<HomePage />);
    await screen.findByText("No conversations yet.");
    fireEvent.click(screen.getByRole("button", { name: "New conversation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("unexpected response");
    expect(screen.getByRole("heading", { name: "Conversation history" })).toBeInTheDocument();
  });

  it("pages by server offset and deduplicates overlapping IDs", async () => {
    const first = Array.from({ length: 20 }, (_, index) => conversation(index + 1));
    const fetch = mockFetch();
    fetch.mockResolvedValueOnce(page(first)).mockResolvedValueOnce(page([first[19], conversation(21)], 20));
    render(<HomePage />);
    fireEvent.click(await list().findByRole("button", { name: "Load more" }));
    await list().findByRole("button", { name: /21 messages/ });
    expect(list().getAllByRole("listitem")).toHaveLength(21);
    expect(String(fetch.mock.calls[1][0])).toContain("offset=20");
  });

  it("ignores a delayed history response after switching conversations", async () => {
    const first = conversation(1);
    const second = conversation(2);
    let respond!: (value: Response) => void;
    const slow = new Promise<Response>((resolve) => { respond = resolve; });
    const fetch = mockFetch();
    fetch.mockResolvedValueOnce(page([first, second])).mockReturnValueOnce(slow)
      .mockResolvedValueOnce(new Response("Unavailable", { status: 503 }));
    render(<HomePage />);
    fireEvent.click(await list().findByRole("button", { name: /1 message$/ }));
    expect(await screen.findByText("Loading conversation…")).toBeInTheDocument();
    fireEvent.click(list().getByRole("button", { name: /2 messages/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("temporarily unavailable");
    await act(async () => respond(history(first)));
    expect(screen.getByRole("alert")).toHaveTextContent("temporarily unavailable");
    expect(fetch.mock.calls[1][1]?.signal?.aborted).toBe(true);
  });

  it("shows safe unreadable-response feedback and lets the user reload", async () => {
    mockFetch().mockResolvedValueOnce(new Response("<html>internal</html>")).mockResolvedValueOnce(page([]));
    render(<HomePage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("unreadable response");
    expect(screen.queryByText(/internal/)).not.toBeInTheDocument();
    fireEvent.click(list().getByRole("button", { name: "Reload list" }));
    await waitFor(() => expect(screen.getByText("No conversations yet.")).toBeInTheDocument());
  });

  it("exposes an accessible mobile conversation toggle", async () => {
    mockFetch().mockResolvedValueOnce(page([]));
    render(<HomePage />);
    await screen.findByText("No conversations yet.");
    const toggle = screen.getByRole("button", { name: "Hide conversations" });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(toggle);
    expect(screen.getByRole("button", { name: "Show conversations" })).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAttribute("aria-controls", "conversation-sidebar");
  });
});
