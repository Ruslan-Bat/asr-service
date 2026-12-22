/**
 * Typed API / upload errors and Russian localization for HTTP status codes and worker error_code.
 */

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string | null;
  readonly retryAfterSec: number | null;
  readonly isNetworkError: boolean;

  constructor(params: {
    message: string;
    status: number;
    detail?: string | null;
    retryAfterSec?: number | null;
    isNetworkError?: boolean;
  }) {
    super(params.message);
    this.name = "ApiError";
    this.status = params.status;
    this.detail = params.detail ?? null;
    this.retryAfterSec = params.retryAfterSec ?? null;
    this.isNetworkError = params.isNetworkError ?? false;
  }
}

export class UploadAbortedError extends Error {
  constructor() {
    super("Загрузка отменена пользователем");
    this.name = "UploadAbortedError";
  }
}

export class SessionExpiredError extends Error {
  constructor(message = "Сессия истекла. Войдите заново.") {
    super(message);
    this.name = "SessionExpiredError";
  }
}

export function parseRetryAfterHeader(headerValue: string | null): number | null {
  if (!headerValue) {
    return null;
  }
  const trimmed = headerValue.trim();
  if (/^\d+$/.test(trimmed)) {
    const seconds = Number.parseInt(trimmed, 10);
    return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
  }
  const dateMs = Date.parse(trimmed);
  if (!Number.isNaN(dateMs)) {
    const deltaSec = Math.ceil((dateMs - Date.now()) / 1000);
    return deltaSec > 0 ? deltaSec : 1;
  }
  return null;
}

export function extractErrorDetail(rawText: string): string | null {
  if (!rawText) {
    return null;
  }
  try {
    const parsed: unknown = JSON.parse(rawText);
    if (parsed && typeof parsed === "object" && "detail" in parsed) {
      const detail = (parsed as { detail: unknown }).detail;
      if (typeof detail === "string" && detail.trim()) {
        return detail.trim();
      }
      if (Array.isArray(detail)) {
        const parts = detail
          .map((item) => {
            if (item && typeof item === "object" && "msg" in item) {
              return String((item as { msg: unknown }).msg);
            }
            return typeof item === "string" ? item : "";
          })
          .filter(Boolean);
        if (parts.length > 0) {
          return parts.join("; ");
        }
      }
    }
  } catch {
    // Response is not JSON.
  }
  return null;
}

export function mapHttpStatusToMessage(
  status: number,
  detail: string | null,
  retryAfterSec: number | null,
): string {
  switch (status) {
    case 400:
      return detail ? `Некорректный запрос: ${detail}` : "Некорректный запрос или пустой файл.";
    case 401:
      return "Сессия истекла. Войдите заново.";
    case 403:
      return "Недостаточно прав для выполнения действия.";
    case 404:
      return "Запись не найдена или была удалена.";
    case 409:
      return detail
        ? `Конфликт операции: ${detail}`
        : "Конфликт состояния задачи (повторите позже или обновите список).";
    case 410:
      return "Текст транскрибации удалён по политике хранения.";
    case 413:
      return "Файл превышает допустимый лимит 500 МБ.";
    case 415:
      return "Неподдерживаемый тип запроса (ожидался multipart/form-data).";
    case 422:
      return detail
        ? `Ошибка валидации: ${detail}`
        : "Недопустимые параметры файла или транскрибации.";
    case 429:
      return retryAfterSec
        ? `Слишком много запросов. Повторите через ${retryAfterSec} с.`
        : "Слишком много запросов. Повторите немного позже.";
    case 503:
      return retryAfterSec
        ? `Сервер перегружен. Повторите через ${retryAfterSec} с.`
        : "Сервер временно перегружен. Повторите немного позже.";
    default:
      if (status >= 500) {
        return `Внутренняя ошибка сервера (HTTP ${status}). Повторите позже.`;
      }
      return detail || `Ошибка запроса (HTTP ${status}).`;
  }
}

export function buildNetworkErrorMessage(): string {
  return (
    "Соединение с сервером прервано во время передачи. " +
    "Проверьте сеть, размер (до 500 МБ) и формат файла, затем попробуйте снова."
  );
}

const JOB_ERROR_CODE_MAP: Readonly<Record<string, string>> = {
  unsupported_media_format:
    "Неподдерживаемый формат контейнера или медиафайла (отклонён проверкой ffprobe).",
  invalid_media: "Повреждённый или нечитаемый медиафайл.",
  no_audio_stream: "В файле не обнаружена аудиодорожка.",
  audio_too_long: "Длительность аудио превышает максимально допустимый лимит (2 часа).",
  ffprobe_timeout: "Превышено время анализа структуры медиафайла (ffprobe).",
  ffmpeg_timeout: "Превышено время конвертации аудио (ffmpeg).",
  gpu_oom: "Недостаточно видеопамяти GPU для обработки этого файла после всех повторов.",
  max_lease_recoveries_exceeded:
    "Задача не завершилась после нескольких автоматических перезапусков воркера.",
  republish_limit_exceeded: "Превышен лимит повторных постановок задачи в очередь.",
  dead_lettered: "Задача исчерпала лимит попыток доставки в очереди обработки.",
  media_not_found: "Исходный медиафайл отсутствует в хранилище.",
  internal_worker_error: "Внутренняя ошибка воркера при распознавании речи.",
};

export function mapJobErrorCode(
  errorCode: string | null,
  errorMessage: string | null = null,
): string {
  if (!errorCode) {
    return errorMessage || "Неизвестная ошибка обработки.";
  }
  const mapped = JOB_ERROR_CODE_MAP[errorCode];
  if (mapped) {
    return mapped;
  }
  return errorMessage ? `${errorCode}: ${errorMessage}` : `Ошибка обработки (${errorCode}).`;
}