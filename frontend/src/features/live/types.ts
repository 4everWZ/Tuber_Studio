export type SceneItemKind =
  | "avatar"
  | "title"
  | "now"
  | "lyrics"
  | "queue"
  | "chat"
  | "gifts"
  | "decoration";

export type SceneBackground = "aqua_journal" | "ocean" | "transparent";

export interface SceneItem {
  id: string;
  kind: SceneItemKind;
  x: number;
  y: number;
  width: number;
  height: number;
  z: number;
  visible: boolean;
  locked: boolean;
  text: string;
}

export interface SceneData {
  width: number;
  height: number;
  title: string;
  background: SceneBackground;
  items: SceneItem[];
}

export interface LiveAsset {
  id?: string;
  url?: string;
  path?: string;
  still_url?: string | null;
}

export interface Live2DMotion {
  group: string;
  index: number;
}

export interface Live2DManifest {
  status?: string;
  message?: string;
  model: string;
  scripts: string[];
  mouth_parameter: string;
  mouth_gain?: number;
  motions: Record<string, Live2DMotion>;
  expressions: Record<string, string>;
  license?: string;
}

export type OcVariant = "mature" | "q";

export interface OcAvatarManifest {
  status: "available" | "unavailable" | string;
  variant: OcVariant | string;
  variants?: string[];
  variants_3d?: string[];
  renderer?: "glb" | "portrait" | string;
  model_3d_url?: string;
  idle_url?: string;
  talking_url?: string;
  blink_url?: string;
}

export interface SongQuality {
  format: string;
  bitrate?: number;
  bits_per_sample?: number;
  sample_rate?: number;
}

export interface SongLyricsLine {
  time: number;
  text: string;
}

export interface SongItem {
  id: string;
  title: string;
  artist?: string;
  audio?: string;
  vocal?: string | null;
  accompaniment?: string | null;
  license_note?: string;
  live_allowed?: boolean;
  commercial_allowed?: boolean;
  lyrics?: SongLyricsLine[];
  cover?: string | null;
  source?: string;
  quality?: SongQuality | null;
}

export interface PlaybackMediaSnapshot {
  mode: "direct" | "sing" | string;
  song?: SongItem | null;
  requester?: string | null;
}

export interface PlaybackSnapshot {
  song?: PlaybackMediaSnapshot | null;
  media?: PlaybackMediaSnapshot | null;
  text?: string | null;
  animation_id?: string | null;
  emotion?: string | null;
  position?: number;
  duration?: number;
  started?: boolean;
  paused?: boolean;
  mouth?: number;
  visual_warning?: string | null;
}

export interface LiveQueueItem {
  id: string;
  type: string;
  text?: string | null;
  requester?: string | null;
  media?: PlaybackMediaSnapshot | null;
  preparation?: [string, string | null] | null;
}

export interface LiveEventItem {
  id?: string | number;
  type: string;
  display_name?: string;
  requester?: string;
  text?: string;
  status?: string;
  reason?: string | null;
  received_at?: number;
}

export interface LiveDialogueItem {
  id: string;
  event_id?: string | number;
  type: string;
  requester?: string;
  status: string;
  text?: string | null;
  song_title?: string | null;
  error?: string | null;
  created_at?: number;
}

export interface LiveCurrentJob {
  id?: string;
  type?: string;
  status?: string;
  requester?: string | null;
  error?: string | null;
  song?: {
    title?: string;
    artist?: string;
    mode?: string;
  } | null;
}

export interface LivePollData {
  id?: string;
  topic: string;
  options: string[];
  counts?: Record<string, number>;
  total_votes?: number;
  complete?: boolean;
  result?: string;
}

export interface LiveViewData {
  scene: SceneData;
  queue: LiveQueueItem[];
  events: LiveEventItem[];
  character?: {
    id?: string;
    version?: number | string;
    name?: string;
  } | null;
  performance?: {
    pets_enabled?: boolean;
    avatar_enabled?: boolean;
  } | null;
  lip_sync?: {
    provider?: string;
    status?: string;
    renderer?: string;
  } | null;
  assets?: LiveAsset[];
  live2d?: Live2DManifest | null;
  oc_avatar?: OcAvatarManifest | null;
  playback?: PlaybackSnapshot | null;
  state: string;
  winding_down?: WindingDownState | null;
  plugins?: LivePluginEntry[];
  plugin_config?: LivePluginSessionConfig | null;
  muted?: boolean;
  server_time?: number;
  overlay_connected?: boolean;
  activities?: LivePollData[];
  poll?: LivePollData | null;
  weather_attribution?: boolean;
}

export interface LiveStudioData extends LiveViewData {
  session_id?: string | null;
  chat?: LiveEventItem[];
  dialogue?: LiveDialogueItem[];
  current?: LiveCurrentJob | null;
  last_spoken?: {
    text?: string | null;
  } | null;
  timings?: Record<string, unknown>;
  error?: string | null;
  live_enabled?: boolean;
  inference_transitioning?: boolean;
}

export interface LiveMusicSettings {
  default_mode: "direct" | "sing";
  volume: number;
  queue_limit: number;
  cooldown_seconds: number;
  request_ttl_seconds?: number;
}

export interface LiveSingingStatus {
  available: boolean;
  reason: string;
}

export interface LiveMusicData {
  settings: LiveMusicSettings;
  songs: SongItem[];
  singing: LiveSingingStatus;
}

export interface OnlineSongItem {
  id: string;
  title: string;
  artist: string;
  album?: string | null;
  duration: number;
  cover?: string | null;
}

export interface OnlineCandidateGroup {
  token: string;
  requester: string;
  songs: OnlineSongItem[];
}

export type OnlineSongSource = "bodian" | "migu";

export interface OnlineSongSettings {
  enabled: boolean;
  usage: "broadcast" | "local_test";
  sources: OnlineSongSource[];
  quality: "flac_preferred" | "high_bitrate";
  fallback_bitrate: number;
  allow_lower_quality: boolean;
  cache_limit_mib: number;
  max_download_mib: number;
  max_duration_seconds: number;
  license_note: string;
  live_allowed: boolean;
  commercial_allowed: boolean;
}

export interface OnlineComponentStatus {
  installed: boolean;
  running: boolean;
  error?: string | null;
  migu_configured?: boolean;
}

export interface OnlineSongsStatus {
  settings: OnlineSongSettings;
  component: OnlineComponentStatus;
  cache_bytes: number;
  candidates: OnlineCandidateGroup[];
}

export interface WeatherLocation {
  name: string;
  latitude: number;
  longitude: number;
}

export interface LiveOptionsData {
  timezone: string | null;
  web_fetch: boolean;
  weather: WeatherLocation | null;
  idle: boolean;
  idle_text: string;
  wind_down_timeout_minutes?: number;
  duplex_barge_in_enabled?: boolean;
  game_planner_enabled?: boolean;
  proactive_commentary_cooldown_seconds?: number;
}

export interface CognitiveBriefData {
  active_goal?: string;
  plan_steps?: string[];
  running_narrative?: string;
  callback_jokes?: string[];
  emotional_stance?: string;
  speaking_hints?: string[];
  game_directives?: string[];
  revision?: number;
  updated_at?: number;
}

export interface LiveCognitiveBrainState {
  scope?: string;
  session_id?: string | null;
  character_id?: string;
  brief?: CognitiveBriefData;
  revision?: number;
  updated_at?: number;
  occupancy_percent?: number | null;
  compact_count?: number;
  active_tokens?: number;
  configured_tokens?: number | null;
  secondary_threshold_percent?: number;
  pending_events?: number;
  pending_reasons?: string[];
  refresh_in_flight?: boolean;
  refresh_count?: number;
  refresh_failures?: number;
  last_refresh_error?: string | null;
}

export interface LiveDuplexArbiterState {
  running?: boolean;
  loops?: {
    perception?: boolean;
    fast_speech?: boolean;
    slow_cognitive?: boolean;
    game_dispatch?: boolean;
  };
  generation?: number;
  interrupt_count?: number;
  interrupted_spoken_pending?: boolean;
  proactive_cooldown_seconds?: number;
  proactive_count?: number;
  perception_queue_depth?: number;
  cognitive_queue_depth?: number;
  game_queue_depth?: number;
  game_executor_hook_attached?: boolean;
  game_dispatches_executed?: number;
  game_dispatch_errors?: number;
}

export interface LiveVoiceBridgeState {
  active: boolean;
  configured: boolean;
  session_id?: string | null;
  started_at?: number | null;
  stopped_at?: number | null;
  utterance_count?: number;
  last_utterance_at?: number | null;
  has_ticket?: boolean;
  call_scope?: string | null;
  duplex_path?: string;
  origin_protocol?: string;
}

export interface LiveBrainStatusData {
  session_id?: string | null;
  state?: string;
  brief?: CognitiveBriefData;
  cognitive_brain?: LiveCognitiveBrainState;
  arbiter?: LiveDuplexArbiterState;
  generation?: number;
  interrupt_count?: number;
  interrupted_spoken?: string | null;
  voice_bridge?: LiveVoiceBridgeState;
}

export interface VoiceBridgeStartResponse {
  active: boolean;
  socket?: string;
  ticket?: string;
  call_scope?: string;
  status?: LiveVoiceBridgeState;
}

export interface CacheCategoryStats {
  bytes: number;
  limit_bytes: number;
  reclaimable_bytes: number;
  protected_bytes: number;
  writing?: boolean;
}

export interface CacheStatusData {
  categories: Record<string, CacheCategoryStats | undefined>;
  settings: Record<string, number>;
  result?: {
    freed_bytes: number;
    removed_files: number;
  };
}

export interface SongRequestRule {
  mode: "free" | "gift_only" | "gift_or_free" | string;
  min_coin: number;
  gift_names: string[];
  danmaku_command?: string;
}

export interface DrawAndGuessRule {
  enabled: boolean;
  trigger_mode: "gift_only" | "danmaku_or_gift" | "host_only" | string;
  min_coin: number;
  gift_names: string[];
  danmaku_command?: string;
  guess_mode?: string;
  round_duration_sec: number;
  cooldown_sec?: number;
}

export interface InteractiveRulesData {
  song_request?: SongRequestRule;
  draw_and_guess?: DrawAndGuessRule;
  turtle_soup?: Record<string, unknown>;
  roast_radio?: Record<string, unknown>;
  game_livestream?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface GameStatusData {
  active_game_id?: string;
  is_active?: boolean;
  owner?: "operator" | "studio" | string;
  control_version?: number;
  planner_enabled?: boolean;
  active_status?: {
    display_name?: string;
    summary?: string;
    current_activity?: string;
    [key: string]: unknown;
  };
}

export interface DrawGuessStroke {
  type: "path" | "circle" | "ellipse" | "rect" | "line" | "polygon" | string;
  d?: string;
  fill?: string;
  stroke?: string;
  width?: number;
  stroke_width?: number;
  strokeWidth?: number;
  cx?: number;
  cy?: number;
  r?: number;
  rx?: number;
  ry?: number;
  x?: number;
  y?: number;
  height?: number;
  x1?: number;
  y1?: number;
  x2?: number;
  y2?: number;
  points?: string | Array<[number, number] | number[]>;
}

export interface DrawGuessStatusData {
  active?: boolean;
  state?: string;
  remaining?: number;
  category?: string;
  theme?: string | null;
  mode?: string;
  use_llm?: boolean;
  llm_generated?: boolean;
  hint?: string;
  hint_level?: number;
  progressive_hint?: string;
  word?: string;
  winner?: string | null;
  trigger_user?: string;
  revealed_strokes?: DrawGuessStroke[];
  total_strokes?: number;
  character?: string;
  scoreboard?: Record<string, number>;
}

export interface TurtleSoupQAItem {
  user?: string;
  display_name?: string;
  question?: string;
  text?: string;
  verdict?: "yes" | "no" | "irrelevant" | "close" | "solved" | string;
  answer?: string;
  spoken_text?: string;
}

export interface TurtleSoupStatusData {
  active?: boolean;
  state?: string;
  surface?: string;
  genre?: string | null;
  trigger_user?: string;
  clues_found?: string[];
  qa_history?: TurtleSoupQAItem[];
  hint_index?: number;
  winner?: string | null;
  answer?: string | null;
  spoken_text?: string;
  llm_generated?: boolean;
}

export interface RoastRadioStatusData {
  active?: boolean;
  mode?: "roast" | "debate" | string;
  topic?: string;
  side_a?: string;
  side_b?: string;
  votes_a?: number;
  votes_b?: number;
  last_roast?: string | null;
  source_bvid?: string | null;
  spoken_text?: string;
}

export interface ColdDirectorStatusData {
  tier?: number;
  tier_label?: string;
  elapsed_seconds?: number;
  idle_seconds?: number;
  next_action_due?: number | null;
  next_action_in_seconds?: number | null;
  seconds_until_next?: number | null;
  last_action_at?: number | null;
  last_segment_kind?: string | null;
  last_spoken_text?: string | null;
  cadence_seconds?: number;
  total_segments?: number;
  active?: boolean;
}

export interface OvertimeStatusData {
  active?: boolean;
  energy?: number;
  threshold?: number;
  base_duration_minutes?: number;
  overtime_minutes?: number;
  max_overtime_minutes?: number;
  extensions_count?: number;
  remaining_seconds?: number;
  scheduled_end_at?: number | null;
  stage?: string;
  last_event_line?: string | null;
}

export interface LiveShowsStatusData {
  state?: string;
  winding_down?: WindingDownState | null;
  plugins?: LivePluginEntry[];
  plugin_config?: LivePluginSessionConfig | null;
  character?: { id?: string; version?: number | string; name?: string } | string | null;
  draw_and_guess?: DrawGuessStatusData | null;
  turtle_soup?: TurtleSoupStatusData | null;
  roast_radio?: RoastRadioStatusData | null;
  cold_director?: ColdDirectorStatusData | null;
  overtime?: OvertimeStatusData | null;
}

export type PluginCategory = "game" | "show" | "music" | "capability" | string;
export type PluginSlot = "stage_activity" | "canvas_overlay" | "audio_stage" | "none" | string;
export type GracefulBoundary = "immediate" | "round_end" | "song_end" | "step_end" | string;
export type RotationTrigger = "manual" | "round_end" | "duration" | "vote" | string;
export type GiftEffectKind =
  | "sentiment"
  | "overtime_extend"
  | "overtime_energy"
  | "plugin_action"
  | "custom"
  | string;

export interface PluginActionSpec {
  action?: string;
  name?: string;
  label: string;
  description?: string;
  params_schema?: Record<string, unknown>;
  supports_chat?: boolean;
  supports_live?: boolean;
  requires_confirmation?: boolean;
  allowed_in_chat?: boolean;
  allowed_in_gift?: boolean;
}

export interface GiftSemanticRule {
  id: string;
  label?: string;
  gift_names: string[];
  gift_ids?: string[];
  min_coin: number;
  max_coin?: number | null;
  meaning: string;
  effect_kind: GiftEffectKind;
  target_plugin_id?: string | null;
  action?: string | null;
  action_params?: Record<string, unknown>;
  energy_bonus?: number;
  extend_minutes?: number;
  require_plugin_enabled?: boolean;
  target_plugin?: string | null;
  effect_action?: string | null;
  effect_params?: Record<string, unknown>;
  enabled: boolean;
  priority: number;
}

export interface GiftCatalogData {
  rules: GiftSemanticRule[];
  unmatched_default_meaning: string;
  plugin_defaults?: GiftSemanticRule[];
  active_overrides?: Record<string, unknown> | null;
}

export interface PluginManifest {
  id: string;
  name: string;
  description?: string;
  category: PluginCategory;
  default_layout?: string;
  exclusive_slots?: PluginSlot[];
  conflicts_with?: string[];
  config_mutex_groups?: string[];
  requires?: string[];
  can_rotate?: boolean;
  graceful_boundary?: GracefulBoundary;
  actions?: PluginActionSpec[];
  default_gift_effects?: GiftSemanticRule[];
  supports_live_tool?: boolean;
  live_tool_schema?: Record<string, unknown> | null;
}

export interface LivePluginEntry {
  manifest: PluginManifest;
  active: boolean;
  enabled: boolean;
  selected_in_slot?: boolean;
  blocking?: boolean;
  has_active_task?: boolean;
  active_task_summary?: string | null;
  status?: Record<string, unknown>;
  status_summary?: Record<string, unknown>;
}

export interface LivePluginSessionConfig {
  enabled_plugins: string[];
  active_slot_plugins: Record<string, string>;
  rotation_enabled: boolean;
  rotation_pool: string[];
  rotation_trigger: RotationTrigger;
  rotation_interval_minutes: number;
  plugin_settings: Record<string, unknown>;
}

export interface MutexConflictItem {
  layer?: string;
  kind: string;
  plugin_id?: string;
  other_plugin_id?: string | null;
  slot?: string | null;
  mutex_group?: string | null;
  reason?: string;
  plugins?: string[];
  slot_or_group?: string | null;
  message?: string;
}

export interface MutexValidationResult {
  valid?: boolean;
  ok?: boolean;
  conflicts: MutexConflictItem[];
  warnings: string[];
  normalized_config?: LivePluginSessionConfig | null;
}

export interface LivePluginsResponse {
  plugins: LivePluginEntry[];
  config: LivePluginSessionConfig;
  validation: MutexValidationResult;
  active_overrides?: Record<string, unknown> | null;
}

export type WindingDownBlockingTask =
  | string
  | {
      kind?: string;
      id?: string;
      name?: string;
      boundary?: string;
    };

export interface WindingDownState {
  active: boolean;
  reason?: string | null;
  source?: string | null;
  blocking_tasks?: WindingDownBlockingTask[];
  started_at?: number | null;
  timeout_minutes?: number | null;
}

export interface LiveScheduleItem {
  id: string;
  kind: "duration" | "once_window" | "daily_window" | string;
  label?: string;
  status?: string;
  enabled?: boolean;
  active?: boolean;
  duration_minutes?: number | null;
  start_local?: string | null;
  end_local?: string | null;
  start_local_display?: string | null;
  end_local_display?: string | null;
  next_start_local_display?: string | null;
  next_end_local_display?: string | null;
  start_time?: string | null;
  end_time?: string | null;
  weekdays?: number[] | null;
  weekday_labels?: string[];
  timezone?: string | null;
  base_duration_minutes?: number | null;
  max_overtime_minutes?: number | null;
  extension_step_minutes?: number | null;
  auto_pause_operations?: boolean;
  remaining_seconds?: number | null;
  created_at?: number;
  next_run_at?: number | null;
}

export interface StardewFarmSnapshot {
  save?: string;
  location?: string;
  x?: number;
  y?: number;
  season?: string;
  day?: number;
  time?: string;
  stamina?: number;
  money?: number;
  slot: number;
  inventory: Array<{ item?: string | null } | null>;
  front?: { key: string } | null;
}

export interface StardewDeviceState {
  session: string;
  epoch: number;
  owner: "operator" | "studio" | string;
  can_act?: boolean;
  farm?: StardewFarmSnapshot | null;
}

export interface StardewDeviceStatus {
  configured: boolean;
  online: boolean;
  state: StardewDeviceState | null;
}

export interface StardewActionReceipt {
  status: string;
  reason?: string;
  error?: string;
}

export interface OverlayPlayMessage {
  type: "play";
  job_id: string;
  generation?: number;
  playback_token: string;
  audio_ref?: string;
  volume?: number;
  media?: PlaybackMediaSnapshot | null;
  text?: string | null;
  animation_id?: string | null;
  emotion?: string | null;
  duration?: number;
  activity?: {
    step: number;
    envelope: number[];
  } | null;
}

export type OverlayWsMessage =
  | { type: "hello" }
  | { type: "standby"; reason?: string }
  | OverlayPlayMessage
  | { type: "stop"; job_id?: string }
  | { type: "preempt"; job_id?: string | null; generation?: number }
  | { type: "character" }
  | { type: "media-control"; job_id: string; paused: boolean };

export interface OverlayAudioActivity {
  step: number;
  envelope: number[];
}

export interface OverlayActiveJob extends OverlayPlayMessage {
  generation: number;
  started: boolean;
}

export interface BilibiliAccountSnapshot {
  state?: string;
  checked_at?: number;
  error?: string | null;
  configured?: {
    sessdata?: boolean;
    csrf?: boolean;
  } | null;
  profile?: {
    uid?: string | number | null;
    name?: string | null;
    coins?: number | null;
    fans?: number | null;
    avatar_url?: string | null;
  } | null;
}
