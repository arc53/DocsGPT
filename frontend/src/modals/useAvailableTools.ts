import { useEffect, useReducer, useState } from 'react';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { selectToken } from '../preferences/preferenceSlice';
import type { AvailableToolType } from './types';

const isObject = (value: unknown) =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const isAvailableTool = (tool: AvailableToolType) =>
  typeof tool?.name === 'string' &&
  typeof tool.displayName === 'string' &&
  typeof tool.description === 'string' &&
  isObject(tool.configRequirements) &&
  Object.values(tool.configRequirements).every(
    (field) =>
      isObject(field) &&
      (field.label == null || typeof field.label === 'string') &&
      (field.enum == null ||
        (Array.isArray(field.enum) &&
          field.enum.every(
            (item) => typeof item === 'string' && item.length > 0,
          ))),
  ) &&
  Array.isArray(tool.actions) &&
  tool.actions.every(isObject);

/** Load the picker or OpenAPI templates. One broken plugin can be skipped. */
export default function useAvailableTools(open: boolean) {
  const token = useSelector(selectToken);
  const [result, setResult] = useState<
    AvailableToolType[] | 'loading' | 'failed'
  >('loading');
  const [attempt, retry] = useReducer((n: number) => n + 1, 0);

  useEffect(() => {
    setResult('loading');
    if (!open) return;
    const controller = new AbortController();
    const { signal } = controller;
    // The headers may arrive while the template body is still stalled.
    const timeout = window.setTimeout(() => {
      controller.abort();
      setResult('failed');
    }, 30_000);
    const load = async () => {
      try {
        const response = await userService.getAvailableTools(token, signal);
        const body = response.ok ? await response.json() : null;
        if (!Array.isArray(body?.data) || body.success === false)
          throw new Error('Invalid available tools response');
        const valid = body.data.filter(isAvailableTool);
        if (body.data.length && !valid.length)
          throw new Error('No usable tool metadata');
        if (!signal.aborted) setResult(valid);
      } catch {
        if (!signal.aborted) setResult('failed');
      } finally {
        window.clearTimeout(timeout);
      }
    };
    void load();
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [attempt, open, token]);

  return {
    tools: Array.isArray(result) ? result : [],
    loading: result === 'loading',
    failed: result === 'failed',
    retry,
  };
}
