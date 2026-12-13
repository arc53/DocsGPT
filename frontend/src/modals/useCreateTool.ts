import { useLayoutEffect, useRef, useState } from 'react';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { selectToken } from '../preferences/preferenceSlice';
import { readerIdFromToken } from '../utils/personLabel';
import { captureWorkspace } from '../workspace/requestWorkspace';
import type { AvailableToolType } from './types';

/** Both quick add and the configuration form create a built-in tool.
 * A dismissal ends the dialog, but the opener still needs the created id.
 */
export default function useCreateTool(
  dialog: 'picker' | 'configuration' | null,
  onCreated: (id: string, dismissed: boolean) => void,
) {
  const token = useSelector(selectToken);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const pending = useRef<{ dismissed: boolean } | null>(null);
  const readerId = readerIdFromToken(token);
  const principal = readerId ? `user:${readerId}` : token && `token:${token}`;

  // A token renewal keeps the caller. A sign-out, another user, or the
  // workspace-keyed picker unmounting invalidates the response.
  useLayoutEffect(() => {
    setFailed(false);
    setSaving(false);
    return () => {
      pending.current = null;
    };
  }, [principal]);

  useLayoutEffect(() => {
    if (pending.current) pending.current.dismissed = true;
    setFailed(false);
  }, [dialog]);

  const create = async (
    tool: AvailableToolType,
    close: () => void,
    config: Record<string, unknown> = {},
    customName?: string,
  ) => {
    // A second activation can reach here before React disables the control.
    if (!dialog || pending.current) return;
    const request = { dismissed: false };
    pending.current = request;
    const workspace = captureWorkspace();
    setSaving(true);
    setFailed(false);
    let id: unknown;
    try {
      const response = await userService.createTool(
        {
          name: tool.name,
          displayName: tool.displayName,
          description: tool.description,
          config,
          customName,
          actions: tool.actions,
          status: true,
        },
        token,
      );
      if (response.ok) id = (await response.json())?.id;
    } catch {
      // Without a valid id the draft stays open for another attempt.
    }
    if (pending.current !== request) return;
    pending.current = null;
    setSaving(false);
    if (!workspace.isCurrent()) return;
    if (typeof id === 'string' && id.trim()) {
      if (!request.dismissed) close();
      onCreated(id, request.dismissed);
    } else if (!request.dismissed) setFailed(true);
  };

  return { create, saving, failed };
}
