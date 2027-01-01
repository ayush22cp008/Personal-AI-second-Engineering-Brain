"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowUpRight, BookOpen, Menu, MessageSquare, Plus, X } from "lucide-react";
import { Button } from "../components/ui/button";
import {
  createConversation,
  listConversations,
  normalizeMessage,
  validMessage,
  type Message,
  type ConversationMetadata,
} from "../lib/conversations";
import { useChat } from "../lib/use-chat";

const pageSize = 20;
const neutralButton = "text-teal-950 hover:bg-teal-950/8";
const dateFormat = new Intl.DateTimeFormat("en", {
  month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
});

function date(value: string) {
  return dateFormat.format(new Date(value));
}

function mergePage(previous: ConversationMetadata[], next: ConversationMetadata[]) {
  const byId = new Map(previous.map((item) => [item.id, item]));
  next.forEach((item) => byId.set(item.id, item));
  return [...byId.values()];
}

function messageStatus(message: Message) {
  switch (message.work_state) {
    case "QUEUED": return "Queued";
    case "RUNNING": return "Running";
    case "RECOVERY_REQUIRED": return "Recovery required";
    case "RECOVERY_QUEUED": return "Recovery queued";
    default: return message.status === "COMPLETED" ? "Completed" :
      message.status === "FAILED" ? "Failed" : message.status === "PENDING" ? "Pending" : "Processing";
  }
}

const failureLabels = new Map([
  ["CONFIGURATION_ERROR", "Provider configuration error"],
  ["AUTH_ERROR", "Provider authentication failed"],
  ["INVALID_REQUEST", "Provider rejected the request"],
  ["RATE_LIMITED", "Provider rate limit reached"],
  ["TIMEOUT", "Provider timed out"],
  ["TRANSIENT_FAILURE", "Temporary provider failure"],
  ["EMPTY_OUTPUT", "Provider returned an empty reply"],
  ["TRUNCATED_OUTPUT", "Provider reply was truncated"],
  ["PROVIDER_ERROR", "Provider reported an error"],
]);

export default function HomePage() {
  const [items, setItems] = useState<ConversationMetadata[]>([]);
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState("");
  const [hasMore, setHasMore] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState("");
  const [menuOpen, setMenuOpen] = useState(true);
  const creationInFlight = useRef(false);
  const selectionVersion = useRef(0);
  const refreshList = useCallback(() => {
    setOffset(0);
    setRefresh((value) => value + 1);
  }, []);
  const chat = useChat(selected, refreshList);
  const { activeHistory, historyError } = chat;

  useEffect(() => {
    const controller = new AbortController();
    setListLoading(true);
    setListError("");
    void listConversations(pageSize, offset, controller.signal)
      .then((page) => {
        if (controller.signal.aborted) return;
        setItems((previous) => mergePage(offset === 0 ? [] : previous, page.items));
        setHasMore(page.items.length === page.limit);
      })
      .catch((error: Error) => {
        if (!controller.signal.aborted) setListError(error.message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setListLoading(false);
      });
    return () => controller.abort();
  }, [offset, refresh]);

  function openConversation(id: string) {
    setMenuOpen(false);
    if (id === selected) return;
    selectionVersion.current += 1;
    chat.clearHistory();
    setSelected(id);
  }

  async function addConversation() {
    if (creationInFlight.current) return;
    creationInFlight.current = true;
    const versionWhenStarted = selectionVersion.current;
    setCreating(true);
    setCreateError("");
    try {
      const created = await createConversation();
      if (versionWhenStarted === selectionVersion.current) openConversation(created.id);
      setItems((previous) => mergePage([{ ...created, message_count: 0 }], previous));
      setOffset(0);
      setRefresh((value) => value + 1);
    } catch (error) {
      setCreateError(error instanceof Error ? error.message : "Conversation could not be created.");
    } finally {
      creationInFlight.current = false;
      setCreating(false);
    }
  }

  const normalized = normalizeMessage(chat.draft);
  const canSend = chat.loaded && validMessage(normalized) &&
    !chat.pending.some((entry) => entry.message === normalized);
  const userIds = new Set(activeHistory?.messages.filter((message) => message.role === "user").map((message) => message.id));

  return (
    <div className="min-h-dvh md:grid md:grid-cols-[18rem_minmax(0,1fr)]">
      <header className="flex items-center justify-between border-b border-teal-950/12 bg-[#e9efea] px-4 py-3 md:hidden">
        <span className="text-sm font-semibold">Engineering Brain</span>
        <Button
          className={neutralButton}
          aria-label={menuOpen ? "Hide conversations" : "Show conversations"}
          aria-expanded={menuOpen}
          aria-controls="conversation-sidebar"
          onClick={() => setMenuOpen((value) => !value)}
        >
          {menuOpen ? <X size={18} aria-hidden /> : <Menu size={18} aria-hidden />}
        </Button>
      </header>
      <aside
        id="conversation-sidebar"
        className={`${menuOpen ? "block" : "hidden"} border-b border-teal-950/12 bg-[#e9efea] p-4 md:block md:border-r md:border-b-0 md:p-5`}
      >
        <div className="mb-7 hidden items-center gap-2.5 text-sm font-semibold md:flex">
          <span className="rounded-md bg-teal-950 p-2 text-white"><BookOpen size={17} aria-hidden /></span>
          Engineering Brain
        </div>
        <Button className="w-full bg-teal-950 text-white hover:bg-teal-800" onClick={addConversation} disabled={creating}>
          <Plus size={16} aria-hidden /> {creating ? "Creating…" : "New conversation"}
        </Button>
        {createError && <p role="alert" className="mt-3 text-sm text-red-800">{createError}</p>}

        <nav aria-label="Conversations" className="mt-6">
          <h2 className="mb-2 px-2 text-sm font-semibold text-teal-950">Conversations</h2>
          <ul className="space-y-1">
            {items.map((item) => (
              <li key={item.id}>
                <Button
                  aria-current={selected === item.id ? "true" : undefined}
                  className={`w-full justify-start text-left ${selected === item.id ? "bg-teal-950/12 text-teal-950" : neutralButton}`}
                  onClick={() => openConversation(item.id)}
                >
                  <MessageSquare size={16} className="shrink-0" aria-hidden />
                  <span className="min-w-0">
                    <span className="block">{date(item.created_at)}</span>
                    <span className="block text-xs font-normal text-teal-950/75">
                      {item.message_count} {item.message_count === 1 ? "message" : "messages"}
                    </span>
                  </span>
                </Button>
              </li>
            ))}
          </ul>
          {listLoading && <p role="status" className="px-2 py-3 text-sm">Loading conversations…</p>}
          {listError && (
            <div className="px-2 py-2">
              <p role="alert" className="text-sm text-red-800">{listError}</p>
              <Button className={neutralButton} onClick={() => setRefresh((value) => value + 1)}>Reload list</Button>
            </div>
          )}
          {!listLoading && !listError && items.length === 0 && (
            <p className="px-2 py-3 text-sm text-teal-950/75">No conversations yet.</p>
          )}
          {!listLoading && !listError && hasMore && (
            <Button className={neutralButton} onClick={() => setOffset((value) => value + pageSize)}>Load more</Button>
          )}
        </nav>
      </aside>
      <main className="min-w-0 px-5 py-8 sm:px-9 md:py-12">
        <section className="mx-auto max-w-3xl" aria-labelledby="conversation-heading">
          <h1 id="conversation-heading" className="text-3xl font-semibold tracking-tight text-teal-950">
            {selected ? "Conversation" : "Conversation history"}
          </h1>
          {!selected && (
            <p className="mt-4 text-sm text-teal-950/80">Choose a conversation to read its messages, or create a new one.</p>
          )}
          {selected && !activeHistory && !historyError && <p role="status" className="mt-4 text-sm">Loading conversation…</p>}
          {historyError && (
            <div className="mt-4">
              <p role="alert" className="text-sm text-red-800">{historyError}</p>
              <Button className={neutralButton} onClick={() => selected && chat.recheck(selected)}>Reload history</Button>
            </div>
          )}
          {activeHistory && (
            <>
              <p className="mt-2 text-sm text-teal-950/75">
                Created <time dateTime={activeHistory.created_at}>{date(activeHistory.created_at)}</time>
              </p>
              {activeHistory.messages.length === 0 && <p className="mt-7 text-sm">No messages in this conversation yet.</p>}
              <ol aria-label="Message history" className="mt-7 space-y-4">
                {activeHistory.messages.map((message) => (
                  <li
                    key={message.id}
                    id={`message-${message.id}`}
                    className={`rounded-xl border border-teal-950/12 p-4 sm:p-5 ${message.role === "assistant" ? "bg-white" : "bg-[#e9efea]"}`}
                  >
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                      <span className="font-semibold">{message.role === "assistant" ? "Assistant" : "You"}</span>
                      <time dateTime={message.created_at}>{date(message.created_at)}</time>
                      <span>{messageStatus(message)}</span>
                    </div>
                    <p className="mt-3 whitespace-pre-wrap [overflow-wrap:anywhere]">{message.content}</p>
                    {message.failure && (
                      <p className="mt-2 text-sm text-red-800">
                        {failureLabels.get(message.failure.code) ?? "Generation attempt failed"}.{" "}
                        {message.failure.provider_retryable ? "Provider marked this failure retryable."
                          : "Provider marked this failure non-retryable."}
                      </p>
                    )}
                    {message.role === "user" && message.retry_eligible && (
                      <Button
                        className={`mt-2 ${neutralButton}`}
                        disabled={chat.retryBlocked.has(message.id)}
                        onClick={() => selected && void chat.retry(selected, message)}
                      >
                        Retry
                      </Button>
                    )}
                    {message.role === "assistant" && message.in_reply_to_message_id &&
                      userIds.has(message.in_reply_to_message_id) && (
                      <a className="mt-3 inline-flex items-center gap-1 text-sm text-teal-800 underline"
                        href={`#message-${message.in_reply_to_message_id}`}>
                        View original message <ArrowUpRight size={14} aria-hidden />
                      </a>
                    )}
                  </li>
                ))}
              </ol>
            </>
          )}
          {selected && (
            <>
              <Button className={`mt-4 ${neutralButton}`} onClick={() => chat.recheck(selected)}>
                Recheck history
              </Button>
              {chat.pollExhausted && <p role="status" className="mt-2 text-sm">Automatic checks paused. Recheck history for updates.</p>}
              {chat.notice && <p role="status" className="mt-2 text-sm">{chat.notice}</p>}
              {chat.pending.length > 0 && (
                <ul aria-label="Unconfirmed submissions" className="mt-4 space-y-3">
                  {chat.pending.map((entry) => {
                    const pending = chat.feedback[entry.idempotency_key];
                    return (
                      <li key={entry.idempotency_key} className="rounded-xl border border-dashed border-teal-950/40 p-4">
                        <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{entry.message}</p>
                        <p role="status" className="mt-2 text-sm">{pending?.notice ??
                          "Send outcome is unconfirmed. Recheck history before resending with the same key."}</p>
                        {pending?.state !== "confirmed" && (
                          <Button className={neutralButton} disabled={!chat.canResend || pending?.state === "sending"}
                            onClick={() => chat.resend(entry)}>
                            Resend same submission
                          </Button>
                        )}
                        {pending?.state === "refused" && (
                          <Button className={neutralButton} onClick={() => chat.abandon(entry)}>Abandon submission</Button>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
              <form
                className="mt-5 rounded-xl border border-teal-950/12 bg-white p-3 sm:p-4"
                onSubmit={(event) => { event.preventDefault(); if (canSend) chat.send(selected); }}
              >
                <label htmlFor="chat-message" className="block text-sm font-semibold">Message</label>
                <textarea
                  id="chat-message"
                  rows={3}
                  className="mt-2 w-full resize-y rounded-lg border border-teal-950/30 p-2 text-base focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-teal-800"
                  value={chat.draft}
                  aria-describedby="message-help"
                  onChange={(event) => chat.setDraft(selected, event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key !== "Enter" || event.nativeEvent.isComposing ||
                      event.keyCode === 229 || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
                    event.preventDefault();
                    if (!event.repeat && canSend) chat.send(selected);
                  }}
                />
                <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
                  <p id="message-help" className="text-sm text-teal-950/75">
                    {normalized && !validMessage(normalized) ? "Use 1–4,000 characters without NUL."
                      : "Enter to send. Shift+Enter for a new line."}
                  </p>
                  <Button type="submit" className="bg-teal-950 text-white hover:bg-teal-800" disabled={!canSend}>Send</Button>
                </div>
                {chat.storageError && <p role="alert" className="mt-2 text-sm text-red-800">{chat.storageError}</p>}
              </form>
            </>
          )}
        </section>
      </main>
    </div>
  );
}
