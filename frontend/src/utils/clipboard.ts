/**
 * Clipboard copy helper with fallback for non-Secure Context environments.
 */

export interface CopyResult {
  ok: boolean;
  usedFallback: boolean;
  error?: string;
}

function legacyCopyViaTextarea(text: string): boolean {
  if (typeof document === "undefined" || !document.body) {
    return false;
  }

  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";

  document.body.appendChild(textarea);
  const selection = document.getSelection();
  const previousRange = selection && selection.rangeCount > 0 ? selection.getRangeAt(0) : null;

  try {
    textarea.focus();
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    document.body.removeChild(textarea);
    if (previousRange && selection) {
      selection.removeAllRanges();
      selection.addRange(previousRange);
    }
  }
}

export async function copyToClipboard(text: string): Promise<CopyResult> {
  if (
    typeof navigator !== "undefined" &&
    navigator.clipboard &&
    typeof navigator.clipboard.writeText === "function"
  ) {
    try {
      await navigator.clipboard.writeText(text);
      return { ok: true, usedFallback: false };
    } catch {
      // Fall through to legacy textarea copy when Clipboard API is blocked.
    }
  }

  const copied = legacyCopyViaTextarea(text);
  if (copied) {
    return { ok: true, usedFallback: true };
  }

  return {
    ok: false,
    usedFallback: true,
    error: "Не удалось скопировать в буфер обмена. Выделите текст и скопируйте вручную.",
  };
}