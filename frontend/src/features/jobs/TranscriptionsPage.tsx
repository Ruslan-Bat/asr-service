import { useCallback, useState } from "react";

import type { TranscriptionOptions } from "../../api/types";
import { UploadDropzone } from "../uploads/UploadDropzone";
import { UploadOptionsPanel } from "../uploads/UploadOptionsPanel";
import { UploadQueueList } from "../uploads/UploadQueueList";
import { loadSavedUploadOptions, saveUploadOptions } from "../uploads/storage";
import { useUploadQueue } from "../uploads/uploadQueueContext";
import { JobDetailModal } from "./JobDetailModal";
import { JobsList } from "./JobsList";

export function TranscriptionsPage() {
  const { addFiles } = useUploadQueue();
  const [options, setOptions] = useState<TranscriptionOptions>(loadSavedUploadOptions);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);

  const handleOptionsChange = useCallback((next: TranscriptionOptions) => {
    setOptions(next);
    saveUploadOptions(next);
  }, []);

  const handleFilesSelected = useCallback(
    (files: FileList | readonly File[]) => {
      addFiles(files, options);
    },
    [addFiles, options],
  );

  return (
    <div className="space-y-6">
      <section className="space-y-4 rounded-2xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6">
        <div>
          <h1 className="text-lg font-semibold text-slate-900">Транскрибация аудио и видео</h1>
          <p className="mt-0.5 text-sm text-slate-500">
            Загрузите один или несколько файлов подряд — после обработки можно прослушать запись и
            скачать готовый текст с таймкодами абзацев.
          </p>
        </div>

        <UploadDropzone onFilesSelected={handleFilesSelected} />
        <UploadOptionsPanel options={options} onChange={handleOptionsChange} />
        <UploadQueueList />
      </section>

      <JobsList onOpenJob={setSelectedJobId} />

      <JobDetailModal jobId={selectedJobId} onClose={() => setSelectedJobId(null)} />
    </div>
  );
}