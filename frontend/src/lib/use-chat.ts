"use client";

import { useEffect, useRef, useState } from "react";
import {
  id, normalizeMessage, readConversation, retryMessage, sendChat, validMessage, withDeadline,
  type ConversationHistory, type Message, type MutationResult, type Submission,
} from "./conversations";

export const outboxKey = "engineering-brain.chat-outbox.v1";
export const pollInterval = 2_000;
export const pollLimit = 90;

type PendingState = "sending" | "unconfirmed" | "refused" | "confirmed";
type Feedback = { state: PendingState; notice: string };

function isSubmission(value: unknown): value is Submission {
  if (typeof value !== "object" || value === null) return false;
  const entry = value as Partial<Submission>;
  return id(entry.conversation_id) && id(entry.idempotency_key) && typeof entry.message === "string" &&
    entry.message === normalizeMessage(entry.message) && validMessage(entry.message);
}

function readOutbox(): Submission[] {
  const raw = sessionStorage.getItem(outboxKey);
  if (raw === null) return [];
  const data: unknown = JSON.parse(raw);
  if (!Array.isArray(data) || !data.every(isSubmission) ||
    new Set(data.map((entry) => entry.idempotency_key)).size !== data.length) throw new Error();
  return data;
}

function persisted(history: ConversationHistory, entry: Submission) {
  return history.id === entry.conversation_id && history.messages.some((row) =>
    row.role === "user" && row.idempotency_key === entry.idempotency_key && row.content === entry.message,
  );
}

export function useChat(selected: string | null, onListChanged: () => void) {
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [outbox, setOutbox] = useState<Submission[]>([]);
  const [feedback, setFeedback] = useState<Record<string, Feedback>>({});
  const [notices, setNotices] = useState<Record<string, string>>({});
  const [loaded, setLoaded] = useState(false);
  const [storageError, setStorageError] = useState("");
  const [history, setHistory] = useState<ConversationHistory | null>(null);
  const [historyError, setHistoryError] = useState("");
  const [pollExhausted, setPollExhausted] = useState(false);
  const [checked, setChecked] = useState(false);
  const [refresh, setRefresh] = useState<Record<string, number>>({});
  const [retryBlocked, setRetryBlocked] = useState<ReadonlySet<string>>(new Set());
  const entries = useRef<Submission[]>([]);
  const inFlight = useRef(new Set<string>());
  const retryLocks = useRef(new Map<string, string>());
  const retrySettled = useRef(new Set<string>());
  const receipts = useRef(new Map<string, Set<string>>());
  const lastHistory = useRef(new Map<string, ConversationHistory>());
  const historyRequest = useRef<{ conversationId: string; controller: AbortController } | null>(null);
  const alive = useRef(false);

  useEffect(() => {
    alive.current = true;
    try {
      entries.current = readOutbox();
      setOutbox(entries.current);
      setLoaded(true);
    } catch {
      setStorageError("The per-tab outbox could not be read. Sending is unavailable until it can be accessed.");
    }
    return () => { alive.current = false; };
  }, []);

  function save(next: Submission[]) {
    try {
      if (next.length) sessionStorage.setItem(outboxKey, JSON.stringify(next));
      else sessionStorage.removeItem(outboxKey);
      entries.current = next;
      setOutbox(next);
      setStorageError("");
      return true;
    } catch {
      setStorageError("The per-tab outbox could not be saved. Your unsent text is still available.");
      return false;
    }
  }

  const generation = selected ? refresh[selected] ?? 0 : 0;
  useEffect(() => {
    if (!selected) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let attempts = 0;
    // Only unlock Retry attempts that finished before this read cycle began.
    const retryAtStart = new Set(retrySettled.current);
    const conversationId = selected;
    historyRequest.current = { conversationId, controller };
    setChecked(false);
    setHistoryError("");
    setPollExhausted(false);

    async function read() {
      attempts += 1;
      let keepPolling = false;
      try {
        const result = await withDeadline((signal) => readConversation(conversationId, signal), controller.signal);
        if (controller.signal.aborted) return;
        setHistory(result);
        setHistoryError("");
        setChecked(true);

        const previous = lastHistory.current.get(conversationId);
        lastHistory.current.set(conversationId, result);
        if (previous && (previous.updated_at !== result.updated_at ||
          previous.messages.length !== result.messages.length)) onListChanged();

        const next = entries.current.filter((entry) => !persisted(result, entry));
        if (next.length !== entries.current.length) {
          const matched = entries.current.filter((entry) => persisted(result, entry));
          if (save(next)) setFeedback((previous) => {
            const updated = { ...previous };
            matched.forEach((entry) => delete updated[entry.idempotency_key]);
            return updated;
          });
        }

        const pendingReceipts = receipts.current.get(conversationId);
        result.messages.forEach((message) => pendingReceipts?.delete(message.id));
        if (!pendingReceipts?.size) receipts.current.delete(conversationId);
        for (const messageId of retryAtStart) {
          if (retryLocks.current.get(messageId) === conversationId && !inFlight.current.has(messageId)) {
            retryLocks.current.delete(messageId);
            retrySettled.current.delete(messageId);
          }
        }
        setRetryBlocked(new Set(retryLocks.current.keys()));
        keepPolling = Boolean(pendingReceipts?.size) || result.messages.some((message) =>
          message.work_state === "QUEUED" || message.work_state === "RUNNING" ||
          message.work_state === "RECOVERY_QUEUED",
        );
      } catch (error) {
        if (controller.signal.aborted) return;
        setHistoryError(error instanceof Error ? error.message : "Could not load history.");
        keepPolling = Boolean(receipts.current.get(conversationId)?.size) ||
          Boolean(lastHistory.current.get(conversationId)?.messages.some((message) =>
            message.work_state === "QUEUED" || message.work_state === "RUNNING" ||
            message.work_state === "RECOVERY_QUEUED",
          ));
      }
      if (keepPolling && attempts < pollLimit) timer = setTimeout(() => void read(), pollInterval);
      else if (keepPolling) setPollExhausted(true);
    }

    void read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [selected, generation, onListChanged]);

  function recheck(conversationId: string) {
    if (historyRequest.current?.conversationId === conversationId) {
      historyRequest.current.controller.abort();
      setChecked(false);
    }
    setRefresh((previous) => ({ ...previous, [conversationId]: (previous[conversationId] ?? 0) + 1 }));
  }

  function setDraft(conversationId: string, text: string) {
    setDrafts((previous) => ({ ...previous, [conversationId]: text }));
  }

  function watch(conversationId: string, result: MutationResult) {
    if (!("messageId" in result)) return;
    const pending = receipts.current.get(conversationId) ?? new Set();
    pending.add(result.messageId);
    receipts.current.set(conversationId, pending);
  }

  async function transmit(entry: Submission) {
    const key = entry.idempotency_key;
    if (inFlight.current.has(key)) return;
    inFlight.current.add(key);
    setFeedback((previous) => ({ ...previous, [key]: { state: "sending", notice: "Sending…" } }));
    const result = await sendChat(entry);
    inFlight.current.delete(key);
    if (!alive.current) return;
    // History may have reconciled while the POST was still in flight.
    if (!entries.current.some((item) => item.idempotency_key === key)) return;
    if ("messageId" in result) {
      watch(entry.conversation_id, result);
      const removed = save(entries.current.filter((item) => item.idempotency_key !== key));
      onListChanged();
      const notice = result.kind === "failed" ? "Stored failure confirmed."
        : result.kind === "completed" ? "Stored reply confirmed." : "Send accepted.";
      setNotices((previous) => ({ ...previous, [entry.conversation_id]: notice }));
      setFeedback((previous) => {
        const updated = { ...previous };
        if (removed) delete updated[key];
        else updated[key] = { state: "confirmed", notice };
        return updated;
      });
    } else {
      setFeedback((previous) => ({
        ...previous,
        [key]: { state: result.kind === "refused" ? "refused" : "unconfirmed", notice: result.notice },
      }));
    }
    recheck(entry.conversation_id);
  }

  function send(conversationId: string) {
    const text = normalizeMessage(drafts[conversationId] ?? "");
    if (!loaded || !validMessage(text) || entries.current.some((entry) =>
      entry.conversation_id === conversationId && entry.message === text,
    )) return;
    try {
      const entry = { conversation_id: conversationId, idempotency_key: crypto.randomUUID(), message: text };
      if (!save([...entries.current, entry])) return;
      setDraft(conversationId, "");
      setNotices((previous) => ({ ...previous, [conversationId]: "" }));
      void transmit(entry);
    } catch {
      setStorageError("Could not create a submission key. Your draft is still available.");
    }
  }

  function resend(entry: Submission) {
    if (!checked || history?.id !== entry.conversation_id || persisted(history, entry) ||
      feedback[entry.idempotency_key]?.state === "confirmed") return;
    void transmit(entry);
  }

  function abandon(entry: Submission) {
    if (feedback[entry.idempotency_key]?.state !== "refused" ||
      inFlight.current.has(entry.idempotency_key)) return;
    if (save(entries.current.filter((item) => item.idempotency_key !== entry.idempotency_key))) {
      setDrafts((previous) => previous[entry.conversation_id] ? previous
        : { ...previous, [entry.conversation_id]: entry.message });
      setFeedback((previous) => {
        const updated = { ...previous };
        delete updated[entry.idempotency_key];
        return updated;
      });
    }
  }

  async function retry(conversationId: string, message: Message) {
    if (!message.retry_eligible || history?.id !== conversationId || retryLocks.current.has(message.id)) return;
    retryLocks.current.set(message.id, conversationId);
    inFlight.current.add(message.id);
    setRetryBlocked(new Set(retryLocks.current.keys()));
    setNotices((previous) => ({ ...previous, [conversationId]: "Requesting Retry…" }));
    const result = await retryMessage(conversationId, message);
    inFlight.current.delete(message.id);
    if (!alive.current) return;
    retrySettled.current.add(message.id);
    watch(conversationId, result);
    setNotices((previous) => ({
      ...previous, [conversationId]: "notice" in result ? result.notice : "Retry accepted.",
    }));
    recheck(conversationId);
  }

  const activeHistory = history?.id === selected ? history : null;
  const pending = outbox.filter((entry) => entry.conversation_id === selected &&
    (!activeHistory || !persisted(activeHistory, entry)));

  return {
    activeHistory, historyError, pollExhausted, storageError, feedback, pending, loaded, retryBlocked,
    canResend: checked && Boolean(activeHistory),
    draft: selected ? drafts[selected] ?? "" : "",
    notice: selected ? notices[selected] : "",
    send, resend, abandon, retry, recheck, setDraft,
    clearHistory: () => {
      historyRequest.current?.controller.abort();
      setHistory(null);
      setHistoryError("");
      setChecked(false);
    },
  };
}
