/**
 * Client-side pre-upload validation for file size and audio/video MIME/extension.
 *
 * Explicitly allows empty file.type ("") on Windows for legitimate media containers
 * such as .mkv, .flac, .opus, and .m4a while blocking obviously non-media files.
 */

const KNOWN_MEDIA_EXTENSIONS: ReadonlySet<string> = new Set([
  ".mp3",
  ".wav",
  ".ogg",
  ".oga",
  ".opus",
  ".flac",
  ".aac",
  ".m4a",
  ".mp4",
  ".m4v",
  ".mov",
  ".mkv",
  ".webm",
  ".avi",
  ".mpeg",
  ".mpg",
  ".m2ts",
  ".ts",
  ".3gp",
  ".3g2",
  ".aiff",
  ".aif",
  ".amr",
  ".caf",
  ".wma",
  ".wmv",
  ".asf",
]);

const DISALLOWED_NON_MEDIA_EXTENSIONS: ReadonlySet<string> = new Set([
  ".txt",
  ".md",
  ".pdf",
  ".doc",
  ".docx",
  ".xls",
  ".xlsx",
  ".ppt",
  ".pptx",
  ".csv",
  ".json",
  ".xml",
  ".html",
  ".htm",
  ".css",
  ".js",
  ".jsx",
  ".tsx",
  ".py",
  ".java",
  ".cpp",
  ".c",
  ".h",
  ".jpg",
  ".jpeg",
  ".png",
  ".gif",
  ".svg",
  ".webp",
  ".bmp",
  ".ico",
  ".zip",
  ".rar",
  ".7z",
  ".tar",
  ".gz",
  ".exe",
  ".dll",
  ".msi",
  ".sh",
  ".bat",
]);

export const FILE_INPUT_ACCEPT =
  "audio/*,video/*,.mkv,.flac,.opus,.m4a,.ogg,.wav,.mp3,.mp4,.webm,.mov,.avi,.amr,.caf,.aac,.3gp,.aiff";

export interface FileValidationResult {
  valid: boolean;
  error?: string;
}

export function getFileExtension(filename: string): string {
  const idx = filename.lastIndexOf(".");
  if (idx <= 0 || idx === filename.length - 1) {
    return "";
  }
  return filename.slice(idx).toLowerCase();
}

export function isVideoMedia(contentType: string | null | undefined, filename: string): boolean {
  if (contentType && contentType.toLowerCase().startsWith("video/")) {
    return true;
  }
  const ext = getFileExtension(filename);
  return ext === ".mp4" || ext === ".webm" || ext === ".mov" || ext === ".mkv" || ext === ".avi";
}

export function validateUploadFile(file: File, maxUploadSizeBytes: number): FileValidationResult {
  if (file.size <= 0) {
    return {
      valid: false,
      error: "Файл пустой (0 байт). Выберите непустой аудио- или видеофайл.",
    };
  }

  if (file.size > maxUploadSizeBytes) {
    return {
      valid: false,
      error: "Файл превышает допустимый лимит 500 МБ.",
    };
  }

  const mime = (file.type || "").split(";")[0]?.trim().toLowerCase() ?? "";
  const ext = getFileExtension(file.name);

  if (mime.startsWith("audio/") || mime.startsWith("video/")) {
    return { valid: true };
  }

  if (ext && KNOWN_MEDIA_EXTENSIONS.has(ext)) {
    return { valid: true };
  }

  if (!mime || mime === "application/octet-stream") {
    if (ext && DISALLOWED_NON_MEDIA_EXTENSIONS.has(ext)) {
      return {
        valid: false,
        error: `Неподдерживаемый тип файла (${ext}). Выберите аудио- или видеофайл.`,
      };
    }
    return { valid: true };
  }

  return {
    valid: false,
    error: `Неподдерживаемый тип файла (${mime}). Выберите аудио- или видеофайл.`,
  };
}