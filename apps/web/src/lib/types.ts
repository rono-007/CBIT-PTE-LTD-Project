export type RoomType = "single" | "double" | "family";
export type BookingStatus =
  | "expected"
  | "waiting"
  | "checked_in"
  | "checked_out"
  | "cancelled"
  | "no_show"
  | "walked";
export type ActionStatus = "pending" | "in_flight" | "confirmed" | "rejected" | "uncertain";
export type WorkerLifecycle = "armed" | "running" | "stopped" | "error";

export interface ParsedRequirements {
  step_free_required: boolean;
  preferred_floors: number[];
  forbidden_floors: number[];
  required_min_type: RoomType | null;
  forbidden_types: RoomType[];
  quiet_preferred: boolean;
  away_from_elevator: boolean;
  near_elevator: boolean;
  high_floor_preferred: boolean;
  low_floor_preferred: boolean;
  ambiguous_phrases: string[];
  notes: string[];
}

export interface RoomState {
  room_number: number;
  floor: number;
  room_type: RoomType;
  occupied: boolean;
  dirty: boolean;
  cleaner_active: boolean;
  repair_active: boolean;
  occupant_booking_id: string | null;
  restriction_reason: string | null;
  restricted_until: string | null;
  last_observed_at: string | null;
}

export interface BookingState {
  booking_id: string;
  guest_name: string;
  room_type: RoomType;
  status: BookingStatus;
  assigned_room: number | null;
  check_in_time: string | null;
  check_out_time: string | null;
  arrival_time: string | null;
  arrival_deadline: string | null;
  step_free: boolean;
  comment: string;
  parsed_requirements: ParsedRequirements;
  last_event_seq: number;
  last_event_time: string | null;
}

export interface MessageState {
  message_id: string;
  booking_id: string | null;
  guest_name: string | null;
  room_number: number | null;
  text: string;
  received_at: string;
  deadline_at: string;
  topics: string[];
  escalate: boolean;
  replied: boolean;
  reply_text: string | null;
  reply_status: string | null;
}

export interface RepairJob {
  repair_id: string;
  room_number: number;
  booking_id: string | null;
  fault_key: string;
  description: string;
  reported_at: string;
  deadline_at: string;
  status: "pending" | "dispatched" | "in_progress" | "finished" | "uncertain";
  started_at: string | null;
  finished_at: string | null;
}

export interface CleaningJob {
  job_id: string;
  room_number: number;
  reason: string;
  created_at: string;
  deadline_at: string;
  status: "pending" | "dispatched" | "in_progress" | "finished" | "cancelled" | "uncertain";
  started_at: string | null;
  finished_at: string | null;
}

export interface NoticeAction {
  action_kind: "close_floor" | "restrict_room" | "move_guest" | "manual_review";
  description: string;
  room_number: number | null;
  floor: number | null;
  booking_id: string | null;
  completed: boolean;
}

export interface NoticeState {
  notice_id: string;
  original_text: string;
  received_at: string;
  deadline_at: string | null;
  status: "received" | "acting" | "verified" | "needs_operator";
  completion_condition: string;
  unresolved_detail: string | null;
  affected_rooms: number[];
  affected_floors: number[];
  actions: NoticeAction[];
}

export interface ActionIntent {
  intent_id: string;
  run_id: string;
  action_type: "assign" | "clean" | "repair" | "reply";
  source: "auto" | "manual";
  priority: number;
  target_key: string;
  payload: Record<string, unknown>;
  reason: string;
  status: ActionStatus;
  uncertainty_detail: string | null;
  http_status: number | null;
  created_at_hotel: string | null;
  updated_at: string | null;
  attempt_count: number;
}

export interface DecisionLog {
  decision_id: string;
  run_id: string;
  hotel_time: string | null;
  category: string;
  trigger: string;
  summary: string;
  reason: string;
  details: Record<string, unknown>;
  intent_id: string | null;
  created_at: string;
}

export interface PriorityItem {
  item_id: string;
  category: "arrival" | "safety_message" | "message" | "repair" | "cleaning" | "notice";
  urgency_rank: number;
  title: string;
  subtitle: string;
  deadline_at: string | null;
  minutes_remaining: number | null;
  action_needed: string;
  room_number: number | null;
  booking_id: string | null;
}

export interface WorkerHealth {
  run_id: string;
  worker_id: string | null;
  pid: number | null;
  lifecycle: WorkerLifecycle;
  heartbeat_at: string | null;
  heartbeat_age_sec: number | null;
  upstream_connected: boolean;
  last_poll_at: string | null;
  last_error: string | null;
}

export interface LocalMetrics {
  arrivals_assigned: number;
  arrivals_waiting: number;
  arrivals_walked: number;
  cleanings_completed: number;
  cleanings_overdue: number;
  replies_sent: number;
  safety_replies_sent: number;
  repairs_finished: number;
  uncertain_actions: number;
  unresolved_items: number;
}

export interface DashboardSnapshot {
  run_id: string;
  mode: "simulator" | "practice" | "final" | string;
  hotel_time: string | null;
  hotel_hhmm: string;
  day_started: boolean;
  day_ended: boolean;
  stale_data: boolean;
  worker: WorkerHealth;
  rooms: RoomState[];
  bookings: BookingState[];
  priority_queue: PriorityItem[];
  messages: MessageState[];
  repairs: RepairJob[];
  cleaning_jobs: CleaningJob[];
  notices: NoticeState[];
  action_history: ActionIntent[];
  decisions: DecisionLog[];
  local_metrics: LocalMetrics;
  official_score: Record<string, unknown> | null;
}
