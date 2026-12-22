/**
 * Complete 100 Whisper large-v3 / large-v3-turbo language codes synchronized with
 * backend/shared/languages.py, localized to Russian via Intl.DisplayNames + explicit fallbacks.
 */

export const WHISPER_LANGUAGE_CODES = [
  "af",
  "am",
  "ar",
  "as",
  "az",
  "ba",
  "be",
  "bg",
  "bn",
  "bo",
  "br",
  "bs",
  "ca",
  "cs",
  "cy",
  "da",
  "de",
  "el",
  "en",
  "es",
  "et",
  "eu",
  "fa",
  "fi",
  "fo",
  "fr",
  "gl",
  "gu",
  "ha",
  "haw",
  "he",
  "hi",
  "hr",
  "ht",
  "hu",
  "hy",
  "id",
  "is",
  "it",
  "ja",
  "jw",
  "ka",
  "kk",
  "km",
  "kn",
  "ko",
  "la",
  "lb",
  "ln",
  "lo",
  "lt",
  "lv",
  "mg",
  "mi",
  "mk",
  "ml",
  "mn",
  "mr",
  "ms",
  "mt",
  "my",
  "ne",
  "nl",
  "nn",
  "no",
  "oc",
  "pa",
  "pl",
  "ps",
  "pt",
  "ro",
  "ru",
  "sa",
  "sd",
  "si",
  "sk",
  "sl",
  "sn",
  "so",
  "sq",
  "sr",
  "su",
  "sv",
  "sw",
  "ta",
  "te",
  "tg",
  "th",
  "tk",
  "tl",
  "tr",
  "tt",
  "uk",
  "ur",
  "uz",
  "vi",
  "yi",
  "yo",
  "yue",
  "zh",
] as const;

export type WhisperLanguageCode = (typeof WHISPER_LANGUAGE_CODES)[number];

export interface LanguageOption {
  code: WhisperLanguageCode;
  label: string;
}

const POPULAR_CODES: readonly WhisperLanguageCode[] = [
  "ru",
  "en",
  "uk",
  "de",
  "fr",
  "es",
  "it",
  "zh",
  "ja",
  "ko",
  "tr",
  "kk",
  "be",
];

// Explicit Russian names for rare or legacy ISO codes where Intl.DisplayNames may return the code.
const EXPLICIT_RU_FALLBACKS: Readonly<Partial<Record<WhisperLanguageCode, string>>> = {
  ba: "Башкирский",
  bo: "Тибетский",
  br: "Бретонский",
  fo: "Фарерский",
  haw: "Гавайский",
  ht: "Гаитянский креольский",
  jw: "Яванский",
  la: "Латинский",
  lb: "Люксембургский",
  ln: "Лингала",
  mg: "Малагасийский",
  mi: "Маори",
  nn: "Норвежский (нюнорск)",
  oc: "Окситанский",
  sn: "Шона",
  su: "Сунданский",
  tl: "Тагальский",
  tt: "Татарский",
  yi: "Идиш",
  yo: "Йоруба",
  yue: "Кантонский",
};

function createDisplayNames(): Intl.DisplayNames | null {
  if (typeof Intl === "undefined" || typeof Intl.DisplayNames !== "function") {
    return null;
  }
  try {
    return new Intl.DisplayNames(["ru"], { type: "language" });
  } catch {
    return null;
  }
}

const ruDisplayNames = createDisplayNames();

function capitalizeFirst(value: string): string {
  if (!value) {
    return value;
  }
  return value.charAt(0).toUpperCase() + value.slice(1);
}

export function getLanguageLabel(code: string | null): string {
  if (!code) {
    return "Автоопределение";
  }
  const normalized = code.toLowerCase() as WhisperLanguageCode;
  const fallback = EXPLICIT_RU_FALLBACKS[normalized];
  if (fallback) {
    return fallback;
  }

  if (ruDisplayNames) {
    try {
      const resolved = ruDisplayNames.of(normalized);
      if (resolved && resolved.toLowerCase() !== normalized) {
        return capitalizeFirst(resolved);
      }
    } catch {
      // Fall back to raw code.
    }
  }
  return normalized.toUpperCase();
}

export function getWhisperLanguageOptions(): LanguageOption[] {
  const popularSet = new Set<string>(POPULAR_CODES);
  const popular: LanguageOption[] = POPULAR_CODES.map((code) => ({
    code,
    label: getLanguageLabel(code),
  }));

  const rest: LanguageOption[] = WHISPER_LANGUAGE_CODES.filter((code) => !popularSet.has(code))
    .map((code) => ({
      code,
      label: getLanguageLabel(code),
    }))
    .sort((a, b) => a.label.localeCompare(b.label, "ru"));

  return [...popular, ...rest];
}