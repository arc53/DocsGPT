import { useEffect, useRef, useState } from 'react';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { selectToken } from '../preferences/preferenceSlice';
import { captureWorkspace } from '../workspace/requestWorkspace';
import type { AvailableToolType } from './types';

/** Both quick add and the configuration form create a built-in tool.
 * Only the open dialog can deliver the new id to its caller.
 */
export default function useCreateTool(
  open: boolean,
  onCreated: (id: string) => void,
) {
  const token = useSelector(selectToken);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const pending = useRef<symbol | null>(null);

  useEffect(() => {
    setFailed(false);
    setSaving(false);
    return () => {
      pending.current = null;
    };
  }, [open, token]);

  const create = async (
    tool: AvailableToolType,
    config: Record<string, unknown> = {},
    customName?: string,
  ) => {
    // A second activation can reach here before React disables the control.
    if (!open || pending.current) return;
    const request = Symbol();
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
    if (typeof id === 'string' && id.trim()) onCreated(id);
    else setFailed(true);
  };

  return { create, saving, failed };
}
