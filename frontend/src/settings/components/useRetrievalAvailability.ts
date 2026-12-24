import { useEffect, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';

import modelService from '../../api/services/modelService';
import userService from '../../api/services/userService';
import { selectFolderWorkspaceId } from '../../components/folders/folderWorkspace';
import { withHiddenModels } from '../../models/modelGroups';
import type { Model } from '../../models/types';
import {
  selectVectorStore,
  setVectorStore,
  vectorStoreInfo,
} from '../../preferences/preferenceSlice';
import {
  type DecisionFeatures,
  NO_DECISION_FEATURES,
  type SourceOcrMode,
  decisionFeatures,
  sourceOcrMode,
} from './RetrievalOptions';

/**
 * What RetrievalOptions may offer on this instance: the hybrid and graphrag
 * retrievers, the decision-model controls and what OCR is (`sourceOcr`, for
 * the "Read scanned pages and images" switch), all from /api/config, and,
 * for screening or graph extraction, the workspace's models. Nothing
 * is fetched until `enabled`. `storeCapabilities` is the vector store's, from
 * the config state (null until it loads); this fetch stores it too, so a
 * failed boot fetch doesn't leave it unknown.
 */
export default function useRetrievalAvailability(
  token: string | null,
  enabled = true,
  screening = false,
) {
  const workspaceId = useSelector(selectFolderWorkspaceId);
  const [graphRAGAvailable, setGraphRAGAvailable] = useState(false);
  const [hybridAvailable, setHybridAvailable] = useState(false);
  const [decision, setDecision] =
    useState<DecisionFeatures>(NO_DECISION_FEATURES);
  const [sourceOcr, setSourceOcr] = useState<SourceOcrMode>('off');
  const [availableModels, setAvailableModels] = useState<Model[]>([]);
  const dispatch = useDispatch();
  const vectorStore = useSelector(selectVectorStore);
  const storeCapabilities = Array.isArray(vectorStore?.capabilities)
    ? vectorStore.capabilities
    : null;

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    userService
      .getConfig()
      .then((response) => response.json())
      .then((config) => {
        if (!cancelled) {
          setGraphRAGAvailable(!!config?.graphrag_available);
          setHybridAvailable(!!config?.hybrid_available);
          setDecision(decisionFeatures(config));
          setSourceOcr(sourceOcrMode(config));
          dispatch(setVectorStore(vectorStoreInfo(config)));
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [enabled, dispatch]);

  // Opening Source settings or Test retrieval also needs the screening
  // choices on instances without GraphRAG.
  const loadModels = enabled && (graphRAGAvailable || screening);
  useEffect(() => {
    setAvailableModels([]);
    if (!loadModels) return;
    let cancelled = false;
    modelService
      .getModels(token)
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (!cancelled && data)
          setAvailableModels(
            modelService.transformModels(withHiddenModels(data)),
          );
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [loadModels, token, workspaceId]);

  return {
    graphRAGAvailable,
    hybridAvailable,
    storeCapabilities,
    availableModels,
    decision,
    sourceOcr,
  };
}
