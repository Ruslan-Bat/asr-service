import { useRef, useState, type ChangeEvent, type DragEvent } from "react";
import { FileAudio, UploadCloud } from "lucide-react";

import { FILE_INPUT_ACCEPT } from "./validation";

interface UploadDropzoneProps {
  onFilesSelected: (files: FileList | readonly File[]) => void;
}

export function UploadDropzone({ onFilesSelected }: UploadDropzoneProps) {
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [dragging, setDragging] = useState(false);

  const handleDragOver = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    event.stopPropagation();
    if (!dragging) {
      setDragging(true);
    }
  };

  const handleDragLeave = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    event.stopPropagation();
    if (event.currentTarget.contains(event.relatedTarget as Node | null)) {
      return;
    }
    setDragging(false);
  };

  const handleDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    event.stopPropagation();
    setDragging(false);
    if (event.dataTransfer.files && event.dataTransfer.files.length > 0) {
      onFilesSelected(event.dataTransfer.files);
    }
  };

  const handleInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    if (event.target.files && event.target.files.length > 0) {
      onFilesSelected(event.target.files);
    }
    // Reset input so selecting the same file again triggers onChange.
    event.target.value = "";
  };

  return (
    <div
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
      className={`rounded-2xl border-2 border-dashed p-6 text-center transition sm:p-8 ${
        dragging
          ? "border-indigo-500 bg-indigo-50/70"
          : "border-slate-300 bg-slate-50/50 hover:border-indigo-400 hover:bg-slate-50"
      }`}
    >
      <input
        ref={inputRef}
        type="file"
        multiple
        accept={FILE_INPUT_ACCEPT}
        onChange={handleInputChange}
        aria-label="Выбрать аудио- или видеофайлы"
        className="hidden"
      />

      <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-2xl bg-indigo-100 text-indigo-600">
        {dragging ? <FileAudio className="h-6 w-6" /> : <UploadCloud className="h-6 w-6" />}
      </div>

      <h2 className="mt-3 text-base font-semibold text-slate-900">
        {dragging ? "Отпустите файлы для загрузки" : "Перетащите аудио или видео сюда"}
      </h2>
      <p className="mt-1 text-sm text-slate-500">
        Можно добавлять несколько файлов подряд — новые встанут в очередь поверх уже идущих загрузок.
      </p>

      <div className="mt-4 flex flex-col items-center justify-center gap-2 sm:flex-row">
        <button
          type="button"
          onClick={() => inputRef.current?.click()}
          className="inline-flex items-center gap-2 rounded-xl bg-indigo-600 px-4 py-2.5 text-sm font-medium text-white shadow-xs transition hover:bg-indigo-700"
        >
          <UploadCloud className="h-4 w-4" />
          Выбрать файлы
        </button>
        <span className="text-xs text-slate-500">
          До 500 МБ на файл · до 2 часов · MP3, WAV, M4A, OGG, OPUS, FLAC, MP4, MKV, WEBM и др.
        </span>
      </div>
    </div>
  );
}