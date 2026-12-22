import { afterEach, describe, expect, it, vi } from "vitest";

import { copyToClipboard } from "../clipboard";

describe("copyToClipboard", () => {
  const originalClipboard = navigator.clipboard;
  const originalExecCommand = document.execCommand;

  afterEach(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: originalClipboard,
      configurable: true,
    });
    document.execCommand = originalExecCommand;
    vi.restoreAllMocks();
  });

  it("uses navigator.clipboard.writeText when available", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const result = await copyToClipboard("asr_live_secret_123");
    expect(result).toEqual({ ok: true, usedFallback: false });
    expect(writeText).toHaveBeenCalledWith("asr_live_secret_123");
  });

  it("falls back to textarea + execCommand when Clipboard API fails or is absent", async () => {
    Object.defineProperty(navigator, "clipboard", {
      value: undefined,
      configurable: true,
    });
    const execMock = vi.fn().mockReturnValue(true);
    document.execCommand = execMock;

    const result = await copyToClipboard("fallback text");
    expect(result).toEqual({ ok: true, usedFallback: true });
    expect(execMock).toHaveBeenCalledWith("copy");
  });

  it("returns explicit error when both Clipboard API and fallback fail", async () => {
    const writeText = vi.fn().mockRejectedValue(new Error("Permission denied"));
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    document.execCommand = vi.fn().mockReturnValue(false);

    const result = await copyToClipboard("blocked");
    expect(result.ok).toBe(false);
    expect(result.usedFallback).toBe(true);
    expect(result.error).toContain("Не удалось скопировать");
  });
});