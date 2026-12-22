/**
 * Display formatting helpers for file sizes, speeds, durations, and dates in Russian locale.
 */

const BYTES_PER_KB = 1024;
const BYTES_PER_MB = 1024 * 1024;
const BYTES_PER_GB = 1024 * 1024 * 1024;

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) {
    return "0 Б";
  }
  if (bytes < BYTES_PER_KB) {
    return `${Math.round(bytes)} Б`;
  }
  if (bytes < BYTES_PER_MB) {
    return `${(bytes / BYTES_PER_KB).toFixed(1)} КБ`;
  }
  if (bytes < BYTES_PER_GB) {
    return `${(bytes / BYTES_PER_MB).toFixed(1)} МБ`;
  }
  return `${(bytes / BYTES_PER_GB).toFixed(2)} ГБ`;
}

export function formatMegabytesPair(loadedBytes: number, totalBytes: number): string {
  const loadedMb = Math.max(0, loadedBytes) / BYTES_PER_MB;
  const totalMb = Math.max(0, totalBytes) / BYTES_PER_MB;
  return `${loadedMb.toFixed(1)} / ${totalMb.toFixed(1)} МБ`;
}

export function formatSpeedMbPerSec(bytesPerSec: number | null): string {
  if (bytesPerSec === null || !Number.isFinite(bytesPerSec) || bytesPerSec <= 0) {
    return "—";
  }
  const mbPerSec = bytesPerSec / BYTES_PER_MB;
  if (mbPerSec < 0.1) {
    const kbPerSec = bytesPerSec / BYTES_PER_KB;
    return `${kbPerSec.toFixed(0)} КБ/с`;
  }
  return `${mbPerSec.toFixed(1)} МБ/с`;
}

export function formatDurationRu(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) {
    return "—";
  }
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;

  if (hours > 0) {
    return `${hours} ч ${minutes} мин ${secs} с`;
  }
  if (minutes > 0) {
    return `${minutes} мин ${secs} с`;
  }
  return `${secs} с`;
}

export function formatDateTimeRu(isoString: string | null): string {
  if (!isoString) {
    return "—";
  }
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) {
    return "—";
  }
  return new Intl.DateTimeFormat("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}