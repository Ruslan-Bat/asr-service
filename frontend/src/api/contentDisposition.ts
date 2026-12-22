/**
 * RFC 8187 Content-Disposition filename parser with UTF-8 filename* priority and filename= fallback.
 */

const FILENAME_STAR_RE = /filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)/i;
const FILENAME_QUOTED_RE = /filename\s*=\s*"([^"\r\n]+)"/i;
const FILENAME_UNQUOTED_RE = /filename\s*=\s*([^;\r\n]+)/i;

function sanitizeDownloadFilename(name: string): string {
  const trimmed = name.trim().replace(/^["']|["']$/g, "");
  // Strip any accidental path separators or control characters.
  const withoutControls = Array.from(trimmed)
    .filter((ch) => {
      const code = ch.charCodeAt(0);
      return code >= 32 && code !== 127;
    })
    .join("");
  const cleaned = withoutControls.replace(/[/\\]/g, "_").trim();
  return cleaned;
}

export function parseContentDispositionFilename(
  headerValue: string | null | undefined,
  fallbackFilename: string,
): string {
  if (!headerValue) {
    return fallbackFilename;
  }

  const starMatch = FILENAME_STAR_RE.exec(headerValue);
  if (starMatch?.[1]) {
    const rawEncoded = starMatch[1].trim().replace(/^["']|["']$/g, "");
    try {
      const decoded = sanitizeDownloadFilename(decodeURIComponent(rawEncoded));
      if (decoded) {
        return decoded;
      }
    } catch {
      // Malformed percent-encoding -> fall back to ASCII filename=.
    }
  }

  const quotedMatch = FILENAME_QUOTED_RE.exec(headerValue);
  if (quotedMatch?.[1]) {
    const cleaned = sanitizeDownloadFilename(quotedMatch[1]);
    if (cleaned) {
      return cleaned;
    }
  }

  const unquotedMatch = FILENAME_UNQUOTED_RE.exec(headerValue);
  if (unquotedMatch?.[1]) {
    const cleaned = sanitizeDownloadFilename(unquotedMatch[1]);
    if (cleaned) {
      return cleaned;
    }
  }

  return fallbackFilename;
}