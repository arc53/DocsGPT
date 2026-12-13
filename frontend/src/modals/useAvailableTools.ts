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
    let active = true;
    const load = async () => {
      try {
        const response = await userService.getAvailableTools(token);
        const body = response.ok ? await response.json() : null;
        if (!Array.isArray(body?.data) || body.success === false)
          throw new Error('Invalid available tools response');
        const valid = body.data.filter(isAvailableTool);
        if (body.data.length && !valid.length)
          throw new Error('No usable tool metadata');
        if (active) setResult(valid);
      } catch {
        if (active) setResult('failed');
      }
    };
    void load();
    return () => {
      active = false;
    };
  }, [attempt, open, token]);

  return {
    tools: Array.isArray(result) ? result : [],
    loading: result === 'loading',
    failed: result === 'failed',
    retry,
  };
}
