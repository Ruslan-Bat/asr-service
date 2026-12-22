import { CheckCircle2, Clock, Loader2, XCircle } from "lucide-react";

import type { JobStatus } from "../api/types";

interface StatusMeta {
  label: string;
  classes: string;
}

const STATUS_META: Readonly<Record<JobStatus, StatusMeta>> = {
  pending: {
    label: "Ожидает очереди",
    classes: "bg-slate-100 text-slate-700 border-slate-200",
  },
  queued: {
    label: "В очереди",
    classes: "bg-amber-50 text-amber-800 border-amber-200",
  },
  processing: {
    label: "Распознавание",
    classes: "bg-indigo-50 text-indigo-700 border-indigo-200",
  },
  completed: {
    label: "Готово",
    classes: "bg-emerald-50 text-emerald-700 border-emerald-200",
  },
  failed: {
    label: "Ошибка",
    classes: "bg-rose-50 text-rose-700 border-rose-200",
  },
};

export function StatusBadge({ status }: { status: JobStatus }) {
  const meta = STATUS_META[status];
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium ${meta.classes}`}
    >
      {status === "processing" && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
      {(status === "pending" || status === "queued") && <Clock className="h-3.5 w-3.5" />}
      {status === "completed" && <CheckCircle2 className="h-3.5 w-3.5" />}
      {status === "failed" && <XCircle className="h-3.5 w-3.5" />}
      {meta.label}
    </span>
  );
}