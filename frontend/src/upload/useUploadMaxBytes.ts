import { useEffect, useState } from 'react';

import userService from '../api/services/userService';

/** The server's default cap on one uploaded file (UPLOAD_MAX_FILE_BYTES). */
export const DEFAULT_UPLOAD_MAX_BYTES = 100 * 1024 * 1024;

/**
 * A size in whole megabytes, as the upload dialog words its cap. A cap under
 * half a megabyte reads "0 MB"; the check itself uses the bytes.
 */
export function wholeMegabytes(bytes: number): number {
  return Math.round(bytes / (1024 * 1024));
}

/**
 * The most one uploaded file may hold, in bytes: the server's
 * UPLOAD_MAX_FILE_BYTES from /api/config. Falls back to the shipped default
 * until the config arrives or when an older backend lacks it; the server
 * refuses a larger file either way.
 */
export default function useUploadMaxBytes(): number {
  const [maxBytes, setMaxBytes] = useState(DEFAULT_UPLOAD_MAX_BYTES);

  useEffect(() => {
    let cancelled = false;
    userService
      .getConfig()
      .then((response) => response.json())
      .then((config) => {
        if (cancelled) return;
        const cap = Number(config?.upload_max_file_bytes);
        if (cap > 0) setMaxBytes(cap);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  return maxBytes;
}
