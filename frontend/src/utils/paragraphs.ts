/**
 * Paragraph grouping and HH:MM:SS timestamp formatting.
 *
 * Kept strictly identical to backend/api/export.py (`group_segments_into_paragraphs`
 * and `format_hms_timestamp`) so on-screen timestamps match downloaded .txt exports.
 */

import type { TranscriptSegment } from "../api/types";

export const DEFAULT_PARAGRAPH_PAUSE_THRESHOLD_SEC = 2.0;
export const DEFAULT_MAX_PARAGRAPH_DURATION_SEC = 45.0;
export const DEFAULT_MAX_PARAGRAPH_CHARS = 600;

export interface TranscriptParagraph {
  start: number;
  end: number;
  text: string;
}

export interface GroupParagraphOptions {
  pauseThresholdSec?: number;
  maxParagraphDurationSec?: number;
  maxParagraphChars?: number;
}

export function formatHmsTimestamp(seconds: number): string {
  const totalSec = Math.max(0, Math.round(seconds));
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const secs = totalSec % 60;
  return [hours, minutes, secs].map((val) => String(val).padStart(2, "0")).join(":");
}

export function groupSegmentsIntoParagraphs(
  segments: readonly TranscriptSegment[],
  options: GroupParagraphOptions = {},
): TranscriptParagraph[] {
  const pauseThresholdSec = options.pauseThresholdSec ?? DEFAULT_PARAGRAPH_PAUSE_THRESHOLD_SEC;
  const maxParagraphDurationSec =
    options.maxParagraphDurationSec ?? DEFAULT_MAX_PARAGRAPH_DURATION_SEC;
  const maxParagraphChars = options.maxParagraphChars ?? DEFAULT_MAX_PARAGRAPH_CHARS;

  const paragraphs: TranscriptParagraph[] = [];

  let paraStart: number | null = null;
  let paraEnd = 0;
  let paraParts: string[] = [];
  let paraChars = 0;

  for (const seg of segments) {
    const segText = seg.text.trim();
    if (!segText) {
      continue;
    }

    const segStart = Math.max(0, seg.start);
    const segEnd = Math.max(segStart, seg.end);

    if (paraStart === null) {
      paraStart = segStart;
      paraEnd = segEnd;
      paraParts = [segText];
      paraChars = segText.length;
      continue;
    }

    const pauseSec = Math.max(0, segStart - paraEnd);
    const projectedEnd = Math.max(paraEnd, segEnd);
    const projectedDuration = projectedEnd - paraStart;
    const projectedChars = paraChars + 1 + segText.length;

    const shouldSplit =
      pauseSec >= pauseThresholdSec ||
      projectedDuration > maxParagraphDurationSec ||
      projectedChars > maxParagraphChars;

    if (shouldSplit) {
      paragraphs.push({
        start: paraStart,
        end: paraEnd,
        text: paraParts.join(" "),
      });
      paraStart = segStart;
      paraEnd = segEnd;
      paraParts = [segText];
      paraChars = segText.length;
    } else {
      paraEnd = projectedEnd;
      paraParts.push(segText);
      paraChars = projectedChars;
    }
  }

  if (paraStart !== null && paraParts.length > 0) {
    paragraphs.push({
      start: paraStart,
      end: paraEnd,
      text: paraParts.join(" "),
    });
  }

  return paragraphs;
}

export function formatParagraphsWithTimestamps(
  text: string | null,
  segments: readonly TranscriptSegment[] | null,
): string {
  const paragraphs = groupSegmentsIntoParagraphs(segments ?? []);
  if (paragraphs.length > 0) {
    return paragraphs
      .map((para) => `[${formatHmsTimestamp(para.start)} - ${formatHmsTimestamp(para.end)}]\n${para.text}`)
      .join("\n\n");
  }

  const trimmed = text?.trim() ?? "";
  if (trimmed) {
    return `[00:00:00 - 00:00:00]\n${trimmed}`;
  }

  return "";
}