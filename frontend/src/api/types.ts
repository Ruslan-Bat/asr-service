/**
 * TypeScript domain contracts synchronized with backend/shared/schemas.py.
 */

export type JobStatus = "pending" | "queued" | "processing" | "completed" | "failed";
export type ExportFormat = "txt" | "srt" | "vtt" | "json";

export interface TranscriptionOptions {
  language: string | null;
  vad_filter: boolean;
  word_timestamps: boolean;
  initial_prompt: string | null;
}

export interface WordTimestamp {
  start: number;
  end: number;
  word: string;
  probability: number | null;
}

export interface TranscriptSegment {
  id: number;
  start: number;
  end: number;
  text: string;
  words?: WordTimestamp[] | null;
}

export interface TranscriptionAcceptedResponse {
  job_id: string;
  status: JobStatus;
  created_at: string;
}

export interface TranscriptionDetailResponse {
  job_id: string;
  status: JobStatus;
  original_filename: string;
  content_type: string;
  file_size_bytes: number;
  language: string | null;
  detected_language: string | null;
  language_probability: number | null;
  duration_sec: number | null;
  processing_time_sec: number | null;
  text: string | null;
  segments: TranscriptSegment[] | null;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string;
  transcript_purged_at: string | null;
  media_url: string | null;
}

export interface TranscriptionListItem {
  job_id: string;
  status: JobStatus;
  original_filename: string;
  content_type: string;
  file_size_bytes: number;
  language: string | null;
  detected_language: string | null;
  duration_sec: number | null;
  processing_time_sec: number | null;
  error_code: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string;
}

export interface TranscriptionListResponse {
  items: TranscriptionListItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface ApiKeyCreateRequest {
  name: string;
}

export interface ApiKeyCreateResponse {
  id: string;
  name: string;
  key_prefix: string;
  api_key: string;
  created_at: string;
}

export interface ApiKeyListItem {
  id: string;
  name: string;
  key_prefix: string;
  is_active: boolean;
  last_used_at: string | null;
  revoked_at: string | null;
  created_at: string;
}

export interface ApiKeyListResponse {
  items: ApiKeyListItem[];
}

export const NON_TERMINAL_STATUSES: ReadonlySet<JobStatus> = new Set([
  "pending",
  "queued",
  "processing",
]);

export function isTerminalJobStatus(status: JobStatus): boolean {
  return status === "completed" || status === "failed";
}