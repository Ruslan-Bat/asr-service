import { describe, expect, it } from "vitest";

import type { TranscriptSegment } from "../../api/types";
import {
  formatHmsTimestamp,
  formatParagraphsWithTimestamps,
  groupSegmentsIntoParagraphs,
} from "../paragraphs";

describe("formatHmsTimestamp", () => {
  it("formats boundaries and rolls over 59.9 cleanly to 00:01:00", () => {
    expect(formatHmsTimestamp(-5)).toBe("00:00:00");
    expect(formatHmsTimestamp(0)).toBe("00:00:00");
    expect(formatHmsTimestamp(59.4)).toBe("00:00:59");
    expect(formatHmsTimestamp(59.9)).toBe("00:01:00");
    expect(formatHmsTimestamp(3599.6)).toBe("01:00:00");
    expect(formatHmsTimestamp(3661.2)).toBe("01:01:01");
  });
});

describe("groupSegmentsIntoParagraphs", () => {
  it("filters blank segments, handles overlapping timestamps, and splits on >=2s pause", () => {
    const segments: TranscriptSegment[] = [
      { id: 0, start: 0.0, end: 10.0, text: " First sentence. " },
      { id: 1, start: 10.1, end: 10.5, text: "   " },
      { id: 2, start: 9.5, end: 12.0, text: "Overlapping start." },
      { id: 3, start: 11.0, end: 11.5, text: "Nested inside prev." },
      { id: 4, start: 14.0, end: 18.0, text: "After 2s pause." },
    ];

    const paras = groupSegmentsIntoParagraphs(segments);
    expect(paras).toEqual([
      {
        start: 0.0,
        end: 12.0,
        text: "First sentence. Overlapping start. Nested inside prev.",
      },
      {
        start: 14.0,
        end: 18.0,
        text: "After 2s pause.",
      },
    ]);
  });

  it("splits predictively when adding current segment exceeds 45s or 600 chars", () => {
    const byDuration = groupSegmentsIntoParagraphs([
      { id: 0, start: 0.0, end: 30.0, text: "Part one." },
      { id: 1, start: 30.5, end: 46.0, text: "Part two pushes over 45s." },
    ]);
    expect(byDuration).toHaveLength(2);
    expect(byDuration[0]).toEqual({ start: 0.0, end: 30.0, text: "Part one." });
    expect(byDuration[1]).toEqual({ start: 30.5, end: 46.0, text: "Part two pushes over 45s." });

    const byChars = groupSegmentsIntoParagraphs([
      { id: 0, start: 0.0, end: 5.0, text: "a".repeat(400) },
      { id: 1, start: 5.5, end: 10.0, text: "b".repeat(200) }, // 400 + 1 + 200 = 601 > 600
    ]);
    expect(byChars).toHaveLength(2);
    expect(byChars[0]?.text).toBe("a".repeat(400));
    expect(byChars[1]?.text).toBe("b".repeat(200));
  });

  it("keeps a single oversized segment intact in its own paragraph", () => {
    const paras = groupSegmentsIntoParagraphs([
      { id: 0, start: 0.0, end: 60.0, text: "x".repeat(750) },
      { id: 1, start: 60.2, end: 62.0, text: "Next short." },
    ]);

    expect(paras).toHaveLength(2);
    expect(paras[0]).toEqual({ start: 0.0, end: 60.0, text: "x".repeat(750) });
    expect(paras[1]).toEqual({ start: 60.2, end: 62.0, text: "Next short." });
  });
});

describe("formatParagraphsWithTimestamps", () => {
  it("matches backend .txt timestamped format and handles fallback/empty speech", () => {
    const formatted = formatParagraphsWithTimestamps("ignored", [
      { id: 0, start: 0.0, end: 8.2, text: "Hello world." },
      { id: 1, start: 8.8, end: 18.4, text: "Second sentence." },
      { id: 2, start: 21.0, end: 59.9, text: "New paragraph after pause." },
    ]);
    expect(formatted).toBe(
      "[00:00:00 - 00:00:18]\nHello world. Second sentence.\n\n" +
        "[00:00:21 - 00:01:00]\nNew paragraph after pause.",
    );

    expect(formatParagraphsWithTimestamps("  Fallback text.  ", [])).toBe(
      "[00:00:00 - 00:00:00]\nFallback text.",
    );
    expect(formatParagraphsWithTimestamps("", [])).toBe("");
    expect(formatParagraphsWithTimestamps(null, [])).toBe("");
  });
});