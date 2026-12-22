import { type TFunction } from 'i18next';

import { ConditionCase } from '../types/workflow';
import { FilePassing } from './documentConfig';
import { StreamOutput } from './streamOutputConfig';
import type { AccessFields } from '../../utils/accessUtils';

// Names and handles are the user's own text: React escapes on render, so
// i18next must not escape them first.
export const NO_ESCAPE = { interpolation: { escapeValue: false } } as const;

export interface AgentNodeConfig {
  agent_type: 'classic' | 'research';
  llm_name?: string;
  /** Null explicitly inherits the run's model. An empty picker still needs a choice. */
  model_id?: string | null;
  /** The step's own prompt text, run while `prompt_id` is unset. */
  system_prompt: string;
  /**
   * A saved prompt the step runs instead of `system_prompt`: a preset name
   * or a prompt's id; null runs the step's own text.
   */
  prompt_id?: string | null;
  /** The message the step sends (empty sends the user's message). */
  prompt_template: string;
  output_variable?: string;
  stream_to_user: boolean;
  sources: string[];
  /** Whole knowledge folders, read live on every run. */
  folders?: string[];
  tools: string[];
  chunks?: string;
  retriever?: string;
  json_schema?: Record<string, unknown>;
  input_documents?: string[];
  file_passing?: FilePassing;
  stream_output?: StreamOutput;
}

export interface UserTool {
  id: string;
  name: string;
  displayName: string;
  customName?: string;
  // Workflow-only builtins (e.g. read_document) are kept here; the classic
  // agent picker filters them out.
  workflow_only?: boolean;
  /** Team sharing: shared tools the caller can't use in their own agents are hidden. */
  access?: AccessFields['access'];
  allowed_actions?: string[];
  ownership?: AccessFields['ownership'];
  /** A paired device's tool names its device here. */
  config?: { device_id?: string } & Record<string, unknown>;
  /** Each action's switch and whether it asks for approval first. */
  actions?: { name?: string; active?: boolean; require_approval?: boolean }[];
  /** Where the tool lives, and its folder in that workspace's tree. */
  workspace?: AccessFields['workspace'];
  folder_id?: string | null;
  folder_path?: { id: string; name: string }[];
}

/**
 * Check an agent node's structured-output schema.
 *
 * Args:
 *   schema: The parsed schema, or undefined when none is set.
 *
 * Returns:
 *   A short English error fragment, or null when the schema is usable.
 */
export function validateJsonSchemaConfig(schema: unknown): string | null {
  if (schema === undefined || schema === null) return null;
  if (typeof schema !== 'object' || Array.isArray(schema)) {
    return 'must be a valid JSON object';
  }

  const schemaObject = schema as Record<string, unknown>;
  if (!('schema' in schemaObject) && !('type' in schemaObject)) {
    return 'must include either a "type" or "schema" field';
  }

  return null;
}

// The schema validators return short English fragments (tests and the
// validation list key off them); these map each to its locale key.
const SCHEMA_ERROR_KEYS: Record<string, string> = {
  'must be a valid JSON object': 'agents.workflow.schema.notObject',
  'must include either a "type" or "schema" field':
    'agents.workflow.schema.missingType',
  'must be valid JSON': 'agents.workflow.schema.invalidJson',
};

/**
 * Translate a JSON schema validation fragment.
 *
 * Args:
 *   t: The i18next translate function.
 *   fragment: The fragment a schema validator returned.
 *
 * Returns:
 *   The translated fragment, or the fragment itself when it is unknown.
 */
export function schemaErrorText(t: TFunction, fragment: string): string {
  const key = SCHEMA_ERROR_KEYS[fragment];
  return key ? t(key) : fragment;
}

/**
 * Give every condition case a unique `case_N` source handle.
 *
 * Args:
 *   cases: The cases as stored.
 *
 * Returns:
 *   The cases, with missing or duplicate handles replaced.
 */
export function normalizeConditionCases(
  cases: ConditionCase[],
): ConditionCase[] {
  const usedHandles = new Set<string>();
  let nextIndex = 0;

  return cases.map((conditionCase) => {
    const candidate = (conditionCase.sourceHandle || '').trim();
    if (candidate && !usedHandles.has(candidate)) {
      usedHandles.add(candidate);
      const match = candidate.match(/^case_(\d+)$/);
      if (match) {
        nextIndex = Math.max(nextIndex, Number(match[1]) + 1);
      }
      return conditionCase;
    }

    while (usedHandles.has(`case_${nextIndex}`)) {
      nextIndex += 1;
    }
    const generatedHandle = `case_${nextIndex}`;
    usedHandles.add(generatedHandle);
    nextIndex += 1;

    return {
      ...conditionCase,
      sourceHandle: generatedHandle,
    };
  });
}

/**
 * The next free `case_N` handle for a new condition case.
 *
 * Args:
 *   cases: The existing cases.
 *
 * Returns:
 *   An unused handle.
 */
export function getNextConditionHandle(cases: ConditionCase[]): string {
  const usedHandles = new Set(
    cases.map((conditionCase) => conditionCase.sourceHandle).filter(Boolean),
  );
  const usedIndices = Array.from(usedHandles)
    .map((handle) => handle.match(/^case_(\d+)$/))
    .filter((match): match is RegExpMatchArray => Boolean(match))
    .map((match) => Number(match[1]));

  let nextIndex = usedIndices.length > 0 ? Math.max(...usedIndices) + 1 : 0;
  while (usedHandles.has(`case_${nextIndex}`)) {
    nextIndex += 1;
  }

  return `case_${nextIndex}`;
}

interface PlacedNode {
  id: string;
  position: { x: number; y: number };
  width?: number | null;
  height?: number | null;
}

// Nodes React Flow hasn't measured yet count as a typical node.
const DEFAULT_NODE_WIDTH = 200;
const DEFAULT_NODE_HEIGHT = 64;
const NODE_GAP = 24;
const MAX_PLACEMENT_STEPS = 50;

/**
 * Find a spot for a new node that doesn't cover an existing one.
 *
 * Starts at `wanted` (the new node's top-left corner) and steps straight down
 * until the new node's box, with a gap around it, clears every other node.
 *
 * Args:
 *   nodes: The nodes already on the canvas.
 *   wanted: Where the new node would ideally go.
 *   size: The new node's expected size.
 *
 * Returns:
 *   The first free top-left position at or below `wanted`.
 */
export function findFreePosition(
  nodes: PlacedNode[],
  wanted: { x: number; y: number },
  size: { width: number; height: number } = {
    width: DEFAULT_NODE_WIDTH,
    height: DEFAULT_NODE_HEIGHT,
  },
): { x: number; y: number } {
  const overlapping = (y: number) =>
    nodes.find((node) => {
      const width = node.width ?? DEFAULT_NODE_WIDTH;
      const height = node.height ?? DEFAULT_NODE_HEIGHT;
      return (
        wanted.x < node.position.x + width + NODE_GAP &&
        wanted.x + size.width + NODE_GAP > node.position.x &&
        y < node.position.y + height + NODE_GAP &&
        y + size.height + NODE_GAP > node.position.y
      );
    });

  let y = wanted.y;
  for (let step = 0; step < MAX_PLACEMENT_STEPS; step += 1) {
    const blocker = overlapping(y);
    if (!blocker) break;
    y = blocker.position.y + (blocker.height ?? DEFAULT_NODE_HEIGHT) + NODE_GAP;
  }
  return { x: wanted.x, y };
}

/** The option the decision model picks when no branch fits; it can't be a branch name. */
export const AI_DECISION_NO_MATCH = 'other';
/** Most branches an AI decision may have: the model takes 2 to 16 options, one of them `other`. */
export const AI_DECISION_MAX_BRANCHES = 15;

/**
 * An AI decision branch name as compared for repeats; the server's
 * `branch_key` folds the same way.
 *
 * Plain lowercasing, which Python's `str.lower()` matches, with final sigma
 * made `σ` because `toLowerCase()` lowercases a word-final `Σ` to `ς`.
 */
export function branchKey(name: string): string {
  return name.toLowerCase().replace(/ς/g, 'σ');
}

/**
 * What is wrong with an AI decision's branch names, confidence floor and fit
 * threshold.
 *
 * Args:
 *   t: The i18next translate function.
 *   title: The node's title.
 *   cases: The node's branches.
 *   minConfidence: The node's `min_confidence`, if set.
 *   fitThreshold: The node's `fit_threshold`, if set.
 *
 * Returns:
 *   The translated errors; empty when there are none.
 */
export function aiDecisionErrors(
  t: TFunction,
  title: string,
  cases: ConditionCase[],
  minConfidence?: unknown,
  fitThreshold?: unknown,
): string[] {
  const errors: string[] = [];
  const seen = new Set<string>();
  cases.forEach((conditionCase) => {
    const branch = (conditionCase.name || '').trim();
    if (!branch) return;
    const key = branchKey(branch);
    if (key === AI_DECISION_NO_MATCH) {
      errors.push(
        t('agents.workflow.validation.aiReservedName', {
          ...NO_ESCAPE,
          name: title,
          branch,
        }),
      );
    } else if (seen.has(key)) {
      errors.push(
        t('agents.workflow.validation.aiDuplicateName', {
          ...NO_ESCAPE,
          name: title,
          branch,
        }),
      );
    }
    seen.add(key);
  });
  if (seen.size > AI_DECISION_MAX_BRANCHES) {
    errors.push(
      t('agents.workflow.validation.aiTooManyBranches', {
        ...NO_ESCAPE,
        name: title,
        max: AI_DECISION_MAX_BRANCHES,
      }),
    );
  }
  if (
    minConfidence !== undefined &&
    minConfidence !== null &&
    (typeof minConfidence !== 'number' ||
      !(minConfidence >= 0 && minConfidence <= 1))
  ) {
    errors.push(
      t('agents.workflow.validation.aiMinConfidence', {
        ...NO_ESCAPE,
        name: title,
      }),
    );
  }
  if (
    fitThreshold !== undefined &&
    fitThreshold !== null &&
    (typeof fitThreshold !== 'number' ||
      !(fitThreshold >= 0 && fitThreshold <= 1))
  ) {
    errors.push(
      t('agents.workflow.validation.aiFitThreshold', {
        ...NO_ESCAPE,
        name: title,
      }),
    );
  }
  return errors;
}

/** A React Flow viewport: the canvas's pan in screen pixels and its zoom. */
export interface CanvasViewport {
  x: number;
  y: number;
  zoom: number;
}

/**
 * The pan that brings a node back into view, or null while it is in view.
 *
 * Used when the docked panel narrows or covers the canvas: a node wholly in
 * what is left visible stays put, otherwise the canvas pans (never zooms) to
 * centre it there, only along the axis it is out of view on.
 *
 * Args:
 *   viewport: The canvas's current pan and zoom.
 *   node: The node's box in flow coordinates (absolute, not loop-relative).
 *   visible: The canvas area left visible, in screen pixels from the
 *     canvas's top-left corner.
 *
 * Returns:
 *   The viewport to pan to, or null when the node is already in view or
 *   nothing of the canvas is visible.
 */
export function panToReveal(
  viewport: CanvasViewport,
  node: { x: number; y: number; width: number; height: number },
  visible: { width: number; height: number },
): CanvasViewport | null {
  if (visible.width <= 0 || visible.height <= 0) return null;
  const { zoom } = viewport;
  const left = node.x * zoom + viewport.x;
  const top = node.y * zoom + viewport.y;
  const inViewX = left >= 0 && left + node.width * zoom <= visible.width;
  const inViewY = top >= 0 && top + node.height * zoom <= visible.height;
  if (inViewX && inViewY) return null;
  return {
    x: inViewX
      ? viewport.x
      : visible.width / 2 - (node.x + node.width / 2) * zoom,
    y: inViewY
      ? viewport.y
      : visible.height / 2 - (node.y + node.height / 2) * zoom,
    zoom,
  };
}
