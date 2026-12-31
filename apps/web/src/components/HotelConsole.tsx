"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Check,
  Pause,
  Play,
  RefreshCw,
} from "lucide-react";
import type {
  BookingState,
  DashboardSnapshot,
  NoticeState,
  RoomState,
} from "@/lib/types";

const POST_HEADERS: HeadersInit = {
  "Content-Type": "application/json",
  "X-Hotel-Ops-Request": "1",
};

const EASE_CLASS = "transition-colors duration-150 ease-[cubic-bezier(0.22,1,0.36,1)]";

function statusDotColor(status: string): string {
  switch (status) {
    case "confirmed":
    case "verified":
    case "finished":
    case "running":
    case "ready":
      return "bg-[#4cc38a]";
    case "uncertain":
    case "needs_operator":
    case "armed":
    case "dirty":
      return "bg-[#d4a259]";
    case "rejected":
    case "error":
    case "stopped":
    case "restricted":
      return "bg-[#e5484d]";
    case "occupied":
      return "bg-[#7ba7cc]";
    default:
      return "bg-[#85858b]";
  }
}

function statusTextColor(status: string): string {
  switch (status) {
    case "confirmed":
    case "verified":
    case "finished":
      return "text-[#4cc38a]";
    case "uncertain":
    case "needs_operator":
      return "text-[#d4a259]";
    case "rejected":
    case "error":
      return "text-[#e5484d]";
    default:
      return "text-[#a1a1a6]";
  }
}

function formatSentenceStatus(status: string): string {
  return status.replace(/_/g, " ");
}

function roomStateMeta(room: RoomState): { key: string; label: string } {
  if (room.restriction_reason) return { key: "restricted", label: "Restricted" };
  if (room.occupied) return { key: "occupied", label: "Occupied" };
  if (room.dirty) return { key: "dirty", label: "Dirty" };
  return { key: "ready", label: "Ready" };
}

export function HotelConsole() {
  const [snapshot, setSnapshot] = useState<DashboardSnapshot | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [sseConnected, setSseConnected] = useState<boolean>(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [actionFeedback, setActionFeedback] = useState<string | null>(null);

  const [selectedRoom, setSelectedRoom] = useState<number>(101);
  const [moveBookingId, setMoveBookingId] = useState<string>("");
  const [moveTargetRoom, setMoveTargetRoom] = useState<string>("");
  const [movePreview, setMovePreview] = useState<{
    valid: boolean;
    blocking_reasons: string[];
    warnings: string[];
    from_room: number | null;
    to_room: number;
    guest_name: string;
  } | null>(null);

  const [replyMessageId, setReplyMessageId] = useState<string>("");
  const [replyText, setReplyText] = useState<string>("");
  const [replyTopics, setReplyTopics] = useState<string>("question");
  const [replyEscalate, setReplyEscalate] = useState<boolean>(false);

  const fetchSnapshot = useCallback(async () => {
    try {
      const res = await fetch("/api/state", { cache: "no-store" });
      if (!res.ok) {
        throw new Error(`State request failed (${res.status})`);
      }
      const data = (await res.json()) as DashboardSnapshot;
      setSnapshot(data);
      setErrorBanner(null);
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : "Failed to load hotel state");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchSnapshot();
    let es: EventSource | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    const connect = () => {
      es = new EventSource("/api/stream");
      es.onopen = () => {
        setSseConnected(true);
        void fetchSnapshot();
      };
      es.addEventListener("snapshot", (ev) => {
        try {
          const parsed = JSON.parse((ev as MessageEvent).data) as DashboardSnapshot;
          setSnapshot(parsed);
          setErrorBanner(null);
          setLoading(false);
        } catch {
          // ignore malformed event
        }
      });
      es.onerror = () => {
        setSseConnected(false);
        es?.close();
        reconnectTimer = setTimeout(connect, 2000);
      };
    };

    connect();
    return () => {
      es?.close();
      if (reconnectTimer) clearTimeout(reconnectTimer);
    };
  }, [fetchSnapshot]);

  const postAction = useCallback(
    async (path: string, body: Record<string, unknown> = {}) => {
      setActionFeedback(null);
      try {
        const res = await fetch(path, {
          method: "POST",
          headers: POST_HEADERS,
          body: JSON.stringify(body),
        });
        const data = (await res.json().catch(() => ({}))) as Record<string, unknown>;
        if (!res.ok) {
          throw new Error(String(data.detail || `Request failed (${res.status})`));
        }
        setActionFeedback(`Action queued (${String(data.status || "ok")})`);
        await fetchSnapshot();
      } catch (err) {
        setActionFeedback(err instanceof Error ? err.message : "Action failed");
      }
    },
    [fetchSnapshot]
  );

  const handlePreviewMove = async () => {
    if (!moveBookingId || !moveTargetRoom) return;
    setActionFeedback(null);
    try {
      const res = await fetch("/api/actions/move/preview", {
        method: "POST",
        headers: POST_HEADERS,
        body: JSON.stringify({
          booking_id: moveBookingId,
          target_room: Number(moveTargetRoom),
          reason: "Operator preview",
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Preview failed");
      setMovePreview(data);
    } catch (err) {
      setActionFeedback(err instanceof Error ? err.message : "Preview failed");
    }
  };

  const roomsByFloor = useMemo(() => {
    const map: Record<number, RoomState[]> = { 1: [], 2: [], 3: [], 4: [] };
    for (const r of snapshot?.rooms ?? []) {
      map[r.floor]?.push(r);
    }
    return map;
  }, [snapshot]);

  const activeRoomObj = useMemo(
    () => snapshot?.rooms.find((r) => r.room_number === selectedRoom) ?? null,
    [snapshot, selectedRoom]
  );

  const activeBooking: BookingState | null = useMemo(() => {
    if (!snapshot || !activeRoomObj?.occupant_booking_id) return null;
    return (
      snapshot.bookings.find((b) => b.booking_id === activeRoomObj.occupant_booking_id) ?? null
    );
  }, [snapshot, activeRoomObj]);

  const roomDecisions = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.decisions
      .filter((d) => JSON.stringify(d.details).includes(String(selectedRoom)))
      .slice(0, 6);
  }, [snapshot, selectedRoom]);

  const workerLifecycle = snapshot?.worker.lifecycle ?? "stopped";
  const isRunning = workerLifecycle === "running";

  if (loading && !snapshot) {
    return (
      <main className="mx-auto flex min-h-screen max-w-[1440px] items-center justify-center p-6">
        <div className="flex items-center gap-3 rounded-xl border border-white/[0.08] bg-[#19191b] px-5 py-4 text-sm text-[#a1a1a6]">
          <RefreshCw className="h-4 w-4 animate-spin text-[#85858b]" strokeWidth={1.5} />
          <span>Connecting to hotel operations backend</span>
        </div>
      </main>
    );
  }

  return (
    <div className="min-h-screen bg-[#141415] text-[#ededed]">
      {/* Persistent Operations Header */}
      <header className="sticky top-0 z-20 border-b border-white/[0.08] bg-[#0f0f10]">
        <div className="mx-auto flex min-h-16 max-w-[1440px] flex-wrap items-center justify-between gap-4 px-6 py-3">
          {/* Left: Brand, Clock, Context */}
          <div className="flex flex-wrap items-center gap-6">
            <div className="flex items-center gap-3">
              <span className="text-base font-medium tracking-[-0.01em] text-[#ededed]">
                Azzurro Ops
              </span>
              <span className="h-4 w-px bg-white/[0.08]" aria-hidden="true" />
              <div className="flex items-baseline gap-2">
                <span className="font-mono-tabular text-lg font-medium text-[#ededed]">
                  {snapshot?.hotel_hhmm ?? "--:--"}
                </span>
                <span className="text-xs text-[#85858b]">Hotel time</span>
              </div>
            </div>

            <div className="hidden items-center gap-4 text-xs text-[#85858b] md:flex">
              <span>
                Mode{" "}
                <span
                  className={
                    snapshot?.mode === "final"
                      ? "text-[#e5484d]"
                      : snapshot?.mode === "practice"
                      ? "text-[#d4a259]"
                      : "text-[#ededed]"
                  }
                >
                  {snapshot?.mode ?? "unknown"}
                </span>
              </span>
              <span>
                Run <span className="font-mono-tabular text-[#a1a1a6]">{snapshot?.run_id}</span>
              </span>
            </div>
          </div>

          {/* Right: Quiet Telemetry + Primary Action */}
          <div className="flex flex-wrap items-center gap-5">
            <div className="flex items-center gap-4 text-xs text-[#a1a1a6]">
              <span className="inline-flex items-center gap-2">
                <span className={`h-2 w-2 rounded-full ${statusDotColor(workerLifecycle)}`} />
                <span className="capitalize">{workerLifecycle}</span>
                {snapshot?.worker.heartbeat_age_sec !== null &&
                  snapshot?.worker.heartbeat_age_sec !== undefined && (
                    <span className="font-mono-tabular text-[#85858b]">
                      {snapshot.worker.heartbeat_age_sec}s
                    </span>
                  )}
              </span>

              <span className="inline-flex items-center gap-2">
                <span
                  className={`h-2 w-2 rounded-full ${
                    snapshot?.worker.upstream_connected ? "bg-[#4cc38a]" : "bg-[#e5484d]"
                  }`}
                />
                <span>{snapshot?.worker.upstream_connected ? "Upstream online" : "Upstream offline"}</span>
              </span>

              <span className="inline-flex items-center gap-2">
                <span
                  className={`h-2 w-2 rounded-full ${
                    sseConnected ? "bg-[#4cc38a]" : "bg-[#d4a259]"
                  }`}
                />
                <span>{sseConnected ? "Live" : "Reconnecting"}</span>
              </span>
            </div>

            {isRunning ? (
              <button
                type="button"
                onClick={() => void postAction("/api/worker/pause")}
                className={`inline-flex h-9 items-center gap-2 rounded-lg border border-white/[0.12] bg-[#232325] px-4 text-sm font-medium text-[#ededed] hover:bg-[#2a2a2d] active:scale-[0.98] ${EASE_CLASS}`}
              >
                <Pause className="h-4 w-4 text-[#a1a1a6]" strokeWidth={1.5} />
                Pause worker
              </button>
            ) : (
              <button
                type="button"
                onClick={() => void postAction("/api/worker/engage")}
                className={`inline-flex h-9 items-center gap-2 rounded-lg bg-[#ededed] px-4 text-sm font-medium text-[#141415] shadow-[inset_0_1px_0_rgba(255,255,255,0.2)] hover:bg-[#dedee0] active:scale-[0.98] ${EASE_CLASS}`}
              >
                <Play className="h-4 w-4" strokeWidth={1.5} />
                Engage worker
              </button>
            )}
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-[1440px] space-y-6 p-6">
        {/* Alerts & Action Feedback */}
        {(errorBanner || snapshot?.stale_data || actionFeedback) && (
          <div className="space-y-2">
            {errorBanner && (
              <div
                role="alert"
                className="flex items-center gap-3 rounded-lg border border-white/[0.08] bg-[#19191b] px-4 py-3 text-sm text-[#e5484d]"
              >
                <AlertTriangle className="h-4 w-4 shrink-0" strokeWidth={1.5} />
                <span>{errorBanner}</span>
              </div>
            )}
            {snapshot?.stale_data && (
              <div
                role="status"
                className="flex items-center gap-3 rounded-lg border border-white/[0.08] bg-[#19191b] px-4 py-3 text-sm text-[#d4a259]"
              >
                <AlertTriangle className="h-4 w-4 shrink-0" strokeWidth={1.5} />
                <span>
                  Data may be stale: worker upstream connection or heartbeat is delayed
                  {snapshot.worker.last_error ? ` (${snapshot.worker.last_error})` : ""}
                </span>
              </div>
            )}
            {actionFeedback && (
              <div className="flex items-center gap-2 rounded-lg border border-white/[0.08] bg-[#19191b] px-4 py-3 text-sm text-[#a1a1a6]">
                <Check className="h-4 w-4 shrink-0 text-[#4cc38a]" strokeWidth={1.5} />
                <span>{actionFeedback}</span>
              </div>
            )}
          </div>
        )}

        {/* Top Row: Compact KPI Strip (numbers only) */}
        <section
          aria-label="Summary and Metrics"
          className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-6"
        >
          {[
            { label: "Assigned", value: snapshot?.local_metrics.arrivals_assigned ?? 0, tone: "text-[#ededed]" },
            { label: "Walked", value: snapshot?.local_metrics.arrivals_walked ?? 0, tone: (snapshot?.local_metrics.arrivals_walked ?? 0) > 0 ? "text-[#e5484d]" : "text-[#ededed]" },
            { label: "Cleanings done", value: snapshot?.local_metrics.cleanings_completed ?? 0, tone: "text-[#ededed]" },
            { label: "Replies sent", value: snapshot?.local_metrics.replies_sent ?? 0, tone: "text-[#ededed]" },
            { label: "Repairs done", value: snapshot?.local_metrics.repairs_finished ?? 0, tone: "text-[#ededed]" },
            { label: "Uncertain writes", value: snapshot?.local_metrics.uncertain_actions ?? 0, tone: (snapshot?.local_metrics.uncertain_actions ?? 0) > 0 ? "text-[#d4a259]" : "text-[#ededed]" },
          ].map((metric) => (
            <div
              key={metric.label}
              className="rounded-xl border border-white/[0.08] bg-[#19191b] px-4 py-4"
            >
              <div className="text-xs text-[#85858b]">{metric.label}</div>
              <div className={`font-mono-tabular mt-2 text-2xl font-medium leading-none ${metric.tone}`}>
                {metric.value}
              </div>
            </div>
          ))}
        </section>

        {/* Primary Grid: 20-Room Architectural Board (8 cols) + Priority Queue (4 cols) */}
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
          <section
            aria-label="Room Board"
            className="rounded-2xl border border-white/[0.08] bg-[#19191b] p-5 lg:col-span-8"
          >
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-baseline gap-3">
                <h2 className="text-sm font-medium text-[#ededed]">Room board</h2>
                <span className="text-xs text-[#85858b]">Floors 4 to 1</span>
              </div>
              <div className="flex flex-wrap items-center gap-4 text-xs text-[#85858b]">
                {[
                  { key: "ready", label: "Ready" },
                  { key: "occupied", label: "Occupied" },
                  { key: "dirty", label: "Dirty" },
                  { key: "restricted", label: "Restricted" },
                ].map((legend) => (
                  <span key={legend.key} className="inline-flex items-center gap-2">
                    <span className={`h-2 w-2 rounded-full ${statusDotColor(legend.key)}`} />
                    <span>{legend.label}</span>
                  </span>
                ))}
              </div>
            </div>

            <div className="space-y-3">
              {[4, 3, 2, 1].map((floor) => (
                <div key={floor} className="flex items-stretch gap-3">
                  <div className="flex w-6 shrink-0 items-center justify-center font-mono-tabular text-xs text-[#85858b]">
                    {floor}F
                  </div>
                  <div className="grid flex-1 grid-cols-2 gap-2 sm:grid-cols-5">
                    {(roomsByFloor[floor] ?? []).map((room) => {
                      const isSelected = room.room_number === selectedRoom;
                      const state = roomStateMeta(room);

                      return (
                        <button
                          key={room.room_number}
                          type="button"
                          onClick={() => setSelectedRoom(room.room_number)}
                          aria-pressed={isSelected}
                          className={`flex min-h-[84px] flex-col justify-between rounded-lg border p-3 text-left active:scale-[0.98] ${EASE_CLASS} ${
                            isSelected
                              ? "border-[#d4a259]/70 bg-[#232325] shadow-[inset_0_1px_0_rgba(255,255,255,0.08)]"
                              : "border-white/[0.06] bg-[#141415] hover:border-white/[0.14] hover:bg-[#1f1f22]"
                          }`}
                        >
                          <div className="flex w-full items-center justify-between gap-2">
                            <span className="font-mono-tabular text-sm font-medium text-[#ededed]">
                              {room.room_number}
                            </span>
                            <span className="text-xs text-[#85858b]">{room.room_type}</span>
                          </div>

                          <div className="mt-3 space-y-1">
                            <div className="flex items-center gap-2 text-xs text-[#a1a1a6]">
                              <span
                                className={`h-2 w-2 shrink-0 rounded-full ${statusDotColor(
                                  state.key
                                )}`}
                              />
                              <span>{state.label}</span>
                            </div>

                            {(room.cleaner_active || room.repair_active) && (
                              <div className="flex flex-wrap gap-2 pl-4 text-xs text-[#85858b]">
                                {room.cleaner_active && <span>Cleaning</span>}
                                {room.repair_active && <span>Repair</span>}
                              </div>
                            )}
                          </div>
                        </button>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          </section>

          {/* Priority Queue */}
          <section
            aria-label="Priority Queue"
            className="flex flex-col rounded-2xl border border-white/[0.08] bg-[#19191b] p-5 lg:col-span-4"
          >
            <div className="mb-4 flex items-baseline justify-between gap-2">
              <h2 className="text-sm font-medium text-[#ededed]">Priority queue</h2>
              <span className="font-mono-tabular text-xs text-[#85858b]">
                {snapshot?.priority_queue.length ?? 0} open
              </span>
            </div>

            {!snapshot?.priority_queue.length ? (
              <div className="flex flex-1 flex-col items-center justify-center rounded-lg border border-white/[0.06] bg-[#141415] p-6 text-center text-sm text-[#85858b]">
                No urgent items
              </div>
            ) : (
              <ul className="max-h-[380px] space-y-2 overflow-y-auto">
                {snapshot.priority_queue.map((item) => {
                  const urgentDot =
                    item.category === "safety_message"
                      ? "bg-[#e5484d]"
                      : item.category === "arrival" || item.category === "notice"
                      ? "bg-[#d4a259]"
                      : "bg-[#85858b]";

                  return (
                    <li key={item.item_id}>
                      <button
                        type="button"
                        onClick={() => {
                          if (item.category === "safety_message" || item.category === "message") {
                            const mid = item.item_id.replace(/^msg:/, "");
                            setReplyMessageId(mid);
                          }
                          const roomMatch = item.title.match(/\b([1-4]0[1-5])\b/);
                          if (roomMatch) {
                            setSelectedRoom(Number(roomMatch[1]));
                          }
                        }}
                        className={`w-full rounded-lg border border-white/[0.06] bg-[#141415] p-3 text-left text-xs hover:border-white/[0.14] hover:bg-[#1f1f22] active:scale-[0.99] ${EASE_CLASS}`}
                      >
                        <div className="flex items-start justify-between gap-3">
                          <div className="flex items-center gap-2">
                            <span className={`h-2 w-2 shrink-0 rounded-full ${urgentDot}`} />
                            <span className="font-medium text-[#ededed]">{item.title}</span>
                          </div>
                          {item.minutes_remaining !== null && (
                            <span
                              className={`font-mono-tabular shrink-0 ${
                                item.minutes_remaining <= 15
                                  ? "text-[#e5484d]"
                                  : "text-[#d4a259]"
                              }`}
                            >
                              {item.minutes_remaining}m
                            </span>
                          )}
                        </div>
                        {item.subtitle && (
                          <p className="mt-1 pl-4 text-[#a1a1a6]">{item.subtitle}</p>
                        )}
                        <p className="mt-1 pl-4 text-[#85858b]">Next: {item.action_needed}</p>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>
        </div>

        {/* Secondary Grid: Selected Room Detail + Notices & Manual Controls */}
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
          {/* Room & Booking Detail */}
          <section
            aria-label="Room and Booking Detail"
            className="rounded-2xl border border-white/[0.08] bg-[#19191b] p-5 lg:col-span-6"
          >
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-baseline gap-2">
                <h2 className="text-sm font-medium text-[#ededed]">
                  Room{" "}
                  <span className="font-mono-tabular">{selectedRoom}</span>
                </h2>
                {activeRoomObj && (
                  <span className="text-xs text-[#85858b]">
                    {activeRoomObj.room_type}, Floor {activeRoomObj.floor}
                  </span>
                )}
              </div>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => void postAction("/api/actions/clean", { room: selectedRoom })}
                  className={`h-8 rounded-lg border border-white/[0.1] bg-[#232325] px-3 text-xs font-medium text-[#ededed] hover:bg-[#2a2a2d] active:scale-[0.98] ${EASE_CLASS}`}
                >
                  Dispatch clean
                </button>
                <button
                  type="button"
                  onClick={() => void postAction("/api/actions/repair", { room: selectedRoom })}
                  className={`h-8 rounded-lg border border-white/[0.1] bg-[#232325] px-3 text-xs font-medium text-[#ededed] hover:bg-[#2a2a2d] active:scale-[0.98] ${EASE_CLASS}`}
                >
                  Dispatch repair
                </button>
              </div>
            </div>

            {activeRoomObj && (
              <div className="space-y-4 text-sm">
                <div className="grid grid-cols-2 gap-4 rounded-lg border border-white/[0.06] bg-[#141415] p-4">
                  <div>
                    <div className="text-xs text-[#85858b]">Status</div>
                    <div className="mt-1 flex items-center gap-2 text-sm text-[#ededed]">
                      <span
                        className={`h-2 w-2 rounded-full ${statusDotColor(
                          roomStateMeta(activeRoomObj).key
                        )}`}
                      />
                      <span>{roomStateMeta(activeRoomObj).label}</span>
                    </div>
                  </div>
                  <div>
                    <div className="text-xs text-[#85858b]">Active tasks</div>
                    <div className="mt-1 text-sm text-[#a1a1a6]">
                      {activeRoomObj.cleaner_active && activeRoomObj.repair_active
                        ? "Cleaning, repair"
                        : activeRoomObj.cleaner_active
                        ? "Cleaning"
                        : activeRoomObj.repair_active
                        ? "Repair"
                        : "None"}
                    </div>
                  </div>
                  {activeRoomObj.restriction_reason && (
                    <div className="col-span-2 text-xs text-[#e5484d]">
                      Restriction: {activeRoomObj.restriction_reason}
                    </div>
                  )}
                </div>

                {activeBooking ? (
                  <div className="space-y-2 rounded-lg border border-white/[0.06] bg-[#141415] p-4 text-xs">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-sm font-medium text-[#ededed]">
                        {activeBooking.guest_name}{" "}
                        <span className="font-mono-tabular text-xs font-normal text-[#85858b]">
                          {activeBooking.booking_id}
                        </span>
                      </span>
                      <span className="text-xs capitalize text-[#a1a1a6]">
                        {formatSentenceStatus(activeBooking.status)}
                      </span>
                    </div>
                    <p className="text-[#a1a1a6]">
                      {activeBooking.comment || "No guest comment"}
                    </p>
                    {activeBooking.parsed_requirements.ambiguous_phrases.length > 0 && (
                      <p className="text-[#d4a259]">
                        Ambiguous: {activeBooking.parsed_requirements.ambiguous_phrases.join(", ")}
                      </p>
                    )}
                    {activeBooking.parsed_requirements.notes.length > 0 && (
                      <p className="text-[#85858b]">
                        Parsed: {activeBooking.parsed_requirements.notes.join("; ")}
                      </p>
                    )}
                  </div>
                ) : (
                  <div className="rounded-lg border border-white/[0.06] bg-[#141415] p-4 text-xs text-[#85858b]">
                    No active guest in room {selectedRoom}
                  </div>
                )}

                {roomDecisions.length > 0 && (
                  <div>
                    <h3 className="mb-2 text-xs font-medium text-[#a1a1a6]">Recent decisions</h3>
                    <ul className="divide-y divide-white/[0.06] rounded-lg border border-white/[0.06] bg-[#141415]">
                      {roomDecisions.map((d) => (
                        <li key={d.decision_id} className="px-3 py-2 text-xs">
                          <span className="text-[#ededed]">{d.summary}</span>
                          <span className="text-[#85858b]"> — {d.reason}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            )}
          </section>

          {/* Midday Notices & Manual Controls */}
          <section
            aria-label="Incident and Notice Panel"
            className="space-y-4 rounded-2xl border border-white/[0.08] bg-[#19191b] p-5 lg:col-span-6"
          >
            <h2 className="text-sm font-medium text-[#ededed]">Notices and manual controls</h2>

            {!snapshot?.notices.length ? (
              <div className="rounded-lg border border-white/[0.06] bg-[#141415] px-4 py-3 text-xs text-[#85858b]">
                No midday notices
              </div>
            ) : (
              <div className="space-y-2">
                {snapshot.notices.map((n: NoticeState) => (
                  <div
                    key={n.notice_id}
                    className="rounded-lg border border-white/[0.08] bg-[#141415] p-4 text-xs"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono-tabular font-medium text-[#ededed]">
                        Notice {n.notice_id}
                      </span>
                      <span className={`inline-flex items-center gap-2 capitalize ${statusTextColor(n.status)}`}>
                        <span className={`h-2 w-2 rounded-full ${statusDotColor(n.status)}`} />
                        {formatSentenceStatus(n.status)}
                      </span>
                    </div>
                    <p className="mt-2 text-sm text-[#ededed]">{n.original_text}</p>
                    {n.deadline_at && (
                      <p className="mt-1 font-mono-tabular text-[#d4a259]">
                        Deadline {n.deadline_at}
                      </p>
                    )}
                    {n.unresolved_detail && (
                      <p className="mt-1 text-[#e5484d]">Unresolved: {n.unresolved_detail}</p>
                    )}
                    <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
                      <span className="text-[#85858b]">{n.completion_condition}</span>
                      {n.status !== "verified" && (
                        <button
                          type="button"
                          onClick={() => void postAction(`/api/notices/${n.notice_id}/verify`)}
                          className={`h-8 rounded-lg border border-white/[0.12] bg-[#232325] px-3 text-xs font-medium text-[#ededed] hover:bg-[#2a2a2d] active:scale-[0.98] ${EASE_CLASS}`}
                        >
                          Mark verified
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}

            {/* Manual Guest Move */}
            <div className="rounded-lg border border-white/[0.06] bg-[#141415] p-4 text-xs">
              <h3 className="mb-3 font-medium text-[#ededed]">Move guest</h3>
              <div className="flex flex-wrap gap-2">
                <input
                  type="text"
                  placeholder="Booking ID"
                  value={moveBookingId}
                  onChange={(e) => setMoveBookingId(e.target.value)}
                  className="h-9 min-w-[140px] flex-1 rounded-lg border border-white/[0.08] bg-[#19191b] px-3 text-xs text-[#ededed] placeholder:text-[#85858b]"
                />
                <input
                  type="number"
                  placeholder="Target room"
                  value={moveTargetRoom}
                  onChange={(e) => setMoveTargetRoom(e.target.value)}
                  className="h-9 w-32 rounded-lg border border-white/[0.08] bg-[#19191b] px-3 text-xs text-[#ededed] placeholder:text-[#85858b]"
                />
                <button
                  type="button"
                  onClick={() => void handlePreviewMove()}
                  className={`h-9 rounded-lg border border-white/[0.1] bg-[#232325] px-3 font-medium text-[#ededed] hover:bg-[#2a2a2d] active:scale-[0.98] ${EASE_CLASS}`}
                >
                  Preview
                </button>
                <button
                  type="button"
                  onClick={() =>
                    void postAction("/api/actions/move", {
                      booking_id: moveBookingId,
                      target_room: Number(moveTargetRoom),
                      reason: "Operator manual guest move",
                    })
                  }
                  className={`h-9 rounded-lg bg-[#ededed] px-3 font-medium text-[#141415] hover:bg-[#dedee0] active:scale-[0.98] ${EASE_CLASS}`}
                >
                  Move
                </button>
              </div>
              {movePreview && (
                <div className="mt-3 rounded-lg border border-white/[0.08] bg-[#19191b] p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[#ededed]">
                      {movePreview.guest_name}{" "}
                      <span className="font-mono-tabular text-[#85858b]">
                        ({movePreview.from_room ?? "unassigned"} → {movePreview.to_room})
                      </span>
                    </span>
                    <span className={movePreview.valid ? "text-[#4cc38a]" : "text-[#e5484d]"}>
                      {movePreview.valid ? "Valid" : "Blocked"}
                    </span>
                  </div>
                  {movePreview.blocking_reasons.length > 0 && (
                    <p className="mt-1 text-[#e5484d]">
                      Blocked: {movePreview.blocking_reasons.join(", ")}
                    </p>
                  )}
                  {movePreview.warnings.length > 0 && (
                    <p className="mt-1 text-[#d4a259]">
                      Warnings: {movePreview.warnings.join(" ")}
                    </p>
                  )}
                </div>
              )}
            </div>

            {/* Manual Guest Reply */}
            <div className="rounded-lg border border-white/[0.06] bg-[#141415] p-4 text-xs">
              <h3 className="mb-3 font-medium text-[#ededed]">Reply to guest</h3>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                <input
                  type="text"
                  placeholder="Message ID"
                  value={replyMessageId}
                  onChange={(e) => setReplyMessageId(e.target.value)}
                  className="h-9 rounded-lg border border-white/[0.08] bg-[#19191b] px-3 text-xs text-[#ededed] placeholder:text-[#85858b]"
                />
                <input
                  type="text"
                  placeholder="Topics"
                  value={replyTopics}
                  onChange={(e) => setReplyTopics(e.target.value)}
                  className="h-9 rounded-lg border border-white/[0.08] bg-[#19191b] px-3 text-xs text-[#ededed] placeholder:text-[#85858b]"
                />
                <label className="flex h-9 items-center gap-2 px-1 text-[#a1a1a6]">
                  <input
                    type="checkbox"
                    checked={replyEscalate}
                    onChange={(e) => setReplyEscalate(e.target.checked)}
                    className="h-4 w-4 rounded border-white/[0.16] bg-[#19191b] accent-[#d4a259]"
                  />
                  Escalate
                </label>
              </div>
              <div className="mt-2 flex gap-2">
                <input
                  type="text"
                  placeholder="Reply message"
                  value={replyText}
                  onChange={(e) => setReplyText(e.target.value)}
                  className="h-9 flex-1 rounded-lg border border-white/[0.08] bg-[#19191b] px-3 text-xs text-[#ededed] placeholder:text-[#85858b]"
                />
                <button
                  type="button"
                  onClick={() =>
                    void postAction("/api/actions/reply", {
                      message_id: replyMessageId,
                      text: replyText,
                      topics: replyTopics
                        .split(",")
                        .map((t) => t.trim())
                        .filter(Boolean),
                      escalate: replyEscalate,
                    })
                  }
                  className={`h-9 rounded-lg border border-white/[0.1] bg-[#232325] px-4 font-medium text-[#ededed] hover:bg-[#2a2a2d] active:scale-[0.98] ${EASE_CLASS}`}
                >
                  Send
                </button>
              </div>
            </div>
          </section>
        </div>

        {/* Bottom: Action History & Optional Official Score */}
        <section
          aria-label="Action History"
          className="rounded-2xl border border-white/[0.08] bg-[#19191b] p-5"
        >
          <div className="mb-4 flex items-baseline justify-between gap-2">
            <h2 className="text-sm font-medium text-[#ededed]">Action history</h2>
            <span className="text-xs text-[#85858b]">
              {snapshot?.day_ended ? "End of day" : "Locally recorded outcomes"}
            </span>
          </div>

          {!snapshot?.action_history.length ? (
            <p className="rounded-lg border border-white/[0.06] bg-[#141415] px-4 py-3 text-xs text-[#85858b]">
              No actions dispatched
            </p>
          ) : (
            <div className="max-h-72 overflow-y-auto rounded-lg border border-white/[0.06] bg-[#141415]">
              <table className="w-full text-left text-xs">
                <thead className="sticky top-0 border-b border-white/[0.08] bg-[#141415] text-[#85858b]">
                  <tr>
                    <th className="px-4 py-3 font-normal">Time</th>
                    <th className="px-4 py-3 font-normal">Source</th>
                    <th className="px-4 py-3 font-normal">Action</th>
                    <th className="px-4 py-3 font-normal">Outcome</th>
                    <th className="px-4 py-3 font-normal">Detail</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-white/[0.06]">
                  {snapshot.action_history.slice(0, 30).map((act) => (
                    <tr
                      key={act.intent_id}
                      className={`hover:bg-[#19191b] ${EASE_CLASS}`}
                    >
                      <td className="font-mono-tabular px-4 py-2 text-[#a1a1a6]">
                        {act.created_at_hotel ? act.created_at_hotel.slice(11, 16) : "--:--"}
                      </td>
                      <td className="px-4 py-2 capitalize text-[#85858b]">{act.source}</td>
                      <td className="px-4 py-2 font-medium text-[#ededed]">{act.target_key}</td>
                      <td className="px-4 py-2">
                        <span
                          className={`inline-flex items-center gap-2 capitalize ${statusTextColor(
                            act.status
                          )}`}
                        >
                          <span className={`h-2 w-2 rounded-full ${statusDotColor(act.status)}`} />
                          {formatSentenceStatus(act.status)}
                        </span>
                      </td>
                      <td className="px-4 py-2 text-[#a1a1a6]">
                        {act.uncertainty_detail || act.reason}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {snapshot?.official_score && (
            <div className="mt-4 rounded-lg border border-white/[0.08] bg-[#141415] p-4 text-xs">
              <div className="mb-2 font-medium text-[#4cc38a]">Official provider score</div>
              <pre className="font-mono-tabular overflow-x-auto text-xs text-[#a1a1a6]">
                {JSON.stringify(snapshot.official_score, null, 2)}
              </pre>
            </div>
          )}
        </section>
      </main>
    </div>
  );
}
