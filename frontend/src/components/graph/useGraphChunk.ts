import { useCallback, useEffect, useState } from 'react';
import { useSelector } from 'react-redux';

import userService from '../../api/services/userService';
import { selectToken } from '../../preferences/preferenceSlice';
import type { GraphChunkFact, GraphNodeChunk } from '../graphViewUtils';

export type GraphChunkStatus = 'loading' | 'ready' | 'error';

/**
 * Fetch one chunk of a graph source and the relationships it supports, for
 * the chunk reader a citation or a chunk tile opens.
 *
 * @param docId The source id.
 * @param chunkId The chunk to load.
 * @returns The chunk (null until it loads), its facts, the status and a retry.
 */
export function useGraphChunk(docId: string, chunkId: string) {
  const token = useSelector(selectToken);
  const [chunk, setChunk] = useState<GraphNodeChunk | null>(null);
  const [facts, setFacts] = useState<GraphChunkFact[]>([]);
  const [status, setStatus] = useState<GraphChunkStatus>('loading');
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setStatus('loading');
    userService
      .getSourceGraphChunk(docId, chunkId, token)
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((body) => {
        if (cancelled) return;
        if (!body?.chunk) throw new Error('No chunk');
        setChunk(body.chunk as GraphNodeChunk);
        setFacts(Array.isArray(body.facts) ? body.facts : []);
        setStatus('ready');
      })
      .catch((error) => {
        if (cancelled) return;
        console.error('Error loading graph chunk:', error);
        setStatus('error');
      });
    return () => {
      cancelled = true;
    };
  }, [docId, chunkId, token, attempt]);

  const retry = useCallback(() => setAttempt((n) => n + 1), []);
  return { chunk, facts, status, retry };
}
