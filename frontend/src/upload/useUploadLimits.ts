import { useEffect, useState } from 'react';

import userService from '../api/services/userService';
import { AUDIO_FILE_ACCEPT } from '../constants/fileUpload';
import { hasAcceptedExtension } from './folderUpload';

const MB = 1024 * 1024;

/** The server's default cap on one uploaded file (UPLOAD_MAX_FILE_BYTES). */
export const DEFAULT_UPLOAD_MAX_BYTES = 100 * MB;

/** The server's default cap on one audio file (STT_MAX_FILE_SIZE_MB). */
export const DEFAULT_UPLOAD_MAX_AUDIO_BYTES = 50 * MB;

export type UploadLimits = {
  /** The most one uploaded file may hold, in bytes. */
  maxFileBytes: number;
  /** The most one audio file may hold, in bytes; never above `maxFileBytes`. */
  maxAudioBytes: number;
};

/**
 * A cap in megabytes as the upload dialog words it: rounded down, so the
 * shown size is never above what the server takes (30 MB less the multipart
 * allowance reads "29 MB", not "30 MB"). Whole megabytes from 1 MB up; a cap
 * under 1 MB reads to a tenth ("0.9 MB") rather than "0 MB". The check itself
 * uses the bytes.
 */
export function wholeMegabytes(bytes: number): number {
  const megabytes = bytes / MB;
  return megabytes >= 1
    ? Math.floor(megabytes)
    : Math.floor(megabytes * 10) / 10;
}

/**
 * Whether the server reads this file as audio, by the suffixes the upload
 * accepts as audio (the backend's SUPPORTED_AUDIO_EXTENSIONS).
 */
export function isAudioUpload(file: File): boolean {
  return (
    typeof file.name === 'string' &&
    hasAcceptedExtension(file, AUDIO_FILE_ACCEPT)
  );
}

/** The cap this file is held to: the audio cap for audio, else the file cap. */
export function uploadCapFor(file: File, limits: UploadLimits): number {
  return isAudioUpload(file) ? limits.maxAudioBytes : limits.maxFileBytes;
}

/**
 * The upload dialog's caps from /api/config: upload_max_file_bytes (the
 * file cap, held under the request cap) and upload_max_audio_bytes (the
 * transcription cap, which refuses the whole upload over one audio file).
 * Falls back to the shipped defaults until the config arrives or when an
 * older backend lacks them; the server refuses a larger file either way.
 */
export default function useUploadLimits(): UploadLimits {
  const [limits, setLimits] = useState<UploadLimits>({
    maxFileBytes: DEFAULT_UPLOAD_MAX_BYTES,
    maxAudioBytes: DEFAULT_UPLOAD_MAX_AUDIO_BYTES,
  });

  useEffect(() => {
    let cancelled = false;
    userService
      .getConfig()
      .then((response) => response.json())
      .then((config) => {
        if (cancelled) return;
        const fileCap = Number(config?.upload_max_file_bytes);
        const audioCap = Number(config?.upload_max_audio_bytes);
        const maxFileBytes = fileCap > 0 ? fileCap : DEFAULT_UPLOAD_MAX_BYTES;
        setLimits({
          maxFileBytes,
          maxAudioBytes: Math.min(
            audioCap > 0 ? audioCap : DEFAULT_UPLOAD_MAX_AUDIO_BYTES,
            maxFileBytes,
          ),
        });
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  return limits;
}
