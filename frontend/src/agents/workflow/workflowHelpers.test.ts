import { describe, expect, it } from 'vitest';

import {
  aiDecisionErrors,
  branchKey,
  findFreePosition,
  panToReveal,
} from './workflowHelpers';

const box = (id: string, x: number, y: number, width = 200, height = 60) => ({
  id,
  position: { x, y },
  width,
  height,
});

describe('findFreePosition', () => {
  it('keeps the wanted spot when nothing is there', () => {
    expect(findFreePosition([box('a', 0, 0)], { x: 400, y: 0 })).toEqual({
      x: 400,
      y: 0,
    });
  });

  it('moves down past a node that covers the spot', () => {
    const spot = findFreePosition([box('a', 380, 0)], { x: 400, y: 0 });
    expect(spot.x).toBe(400);
    expect(spot.y).toBeGreaterThanOrEqual(60 + 24);
  });

  it('keeps moving down past a column of nodes', () => {
    const nodes = [box('a', 400, 0), box('b', 400, 84), box('c', 400, 168)];
    const spot = findFreePosition(nodes, { x: 400, y: 0 });
    expect(spot.y).toBeGreaterThanOrEqual(168 + 60 + 24);
  });

  it('uses a default size for nodes React Flow has not measured yet', () => {
    const spot = findFreePosition([{ id: 'a', position: { x: 400, y: 0 } }], {
      x: 450,
      y: 10,
    });
    expect(spot.y).toBeGreaterThan(10);
  });
});

describe('aiDecisionErrors', () => {
  const t = ((key: string) => key) as unknown as Parameters<
    typeof aiDecisionErrors
  >[0];
  const branch = (name: string, i: number) => ({
    name,
    expression: '',
    sourceHandle: `case_${i}`,
  });

  it('accepts distinct names and a confidence from 0 to 1', () => {
    expect(
      aiDecisionErrors(
        t,
        'Route',
        [branch('Billing', 0), branch('Support', 1)],
        0.6,
      ),
    ).toEqual([]);
  });

  it('rejects other, a repeated name, too many branches and a bad confidence', () => {
    const many = Array.from({ length: 16 }, (_, i) => branch(`b${i}`, i));
    expect(
      aiDecisionErrors(
        t,
        'Route',
        [branch('Other', 0), branch('Billing', 1), branch('billing', 2)],
        2,
      ),
    ).toEqual([
      'agents.workflow.validation.aiReservedName',
      'agents.workflow.validation.aiDuplicateName',
      'agents.workflow.validation.aiMinConfidence',
    ]);
    expect(aiDecisionErrors(t, 'Route', many)).toEqual([
      'agents.workflow.validation.aiTooManyBranches',
    ]);
  });

  it('checks the fit threshold from 0 to 1', () => {
    const two = [branch('Billing', 0), branch('Support', 1)];
    expect(aiDecisionErrors(t, 'Route', two, undefined, 0.5)).toEqual([]);
    expect(aiDecisionErrors(t, 'Route', two, undefined, 1.2)).toEqual([
      'agents.workflow.validation.aiFitThreshold',
    ]);
  });

  it('folds case like the server: ẞ/ß and ΟΔΟΣ/οδοσ repeat, ı/i and Straße/STRASSE do not', () => {
    const dup = ['agents.workflow.validation.aiDuplicateName'];
    expect(
      aiDecisionErrors(t, 'Route', [branch('ẞ', 0), branch('ß', 1)]),
    ).toEqual(dup);
    expect(
      aiDecisionErrors(t, 'Route', [branch('ΟΔΟΣ', 0), branch('οδοσ', 1)]),
    ).toEqual(dup);
    expect(
      aiDecisionErrors(t, 'Route', [branch('ı', 0), branch('i', 1)]),
    ).toEqual([]);
    expect(
      aiDecisionErrors(t, 'Route', [branch('Straße', 0), branch('STRASSE', 1)]),
    ).toEqual([]);
  });
});

describe('branchKey', () => {
  it('matches the server fold on the cases JavaScript and Python lowercase differently', () => {
    // Python: 'ΟΔΟΣ'.lower() == 'οδοσ'; JavaScript gives 'οδος' before the fold.
    expect(branchKey('ΟΔΟΣ')).toBe('οδοσ');
    expect(branchKey('İ')).toBe('i\u0307');
    expect(branchKey('Other')).toBe('other');
  });
});

describe('panToReveal', () => {
  const node = { x: 600, y: 100, width: 200, height: 60 };
  const viewport = { x: 0, y: 0, zoom: 1 };

  it('leaves the canvas alone while the node is in view', () => {
    expect(
      panToReveal(viewport, node, { width: 1000, height: 600 }),
    ).toBeNull();
  });

  it('pans the node into the middle of what the panel left uncovered', () => {
    // The panel took the canvas down to 700px: the node's right edge (800)
    // is under it.
    expect(panToReveal(viewport, node, { width: 700, height: 600 })).toEqual({
      x: 350 - 700,
      y: 0,
      zoom: 1,
    });
  });

  it('keeps the zoom and works in screen pixels', () => {
    // At zoom 2 the node sits at 1200..1600 on screen.
    expect(
      panToReveal({ x: 0, y: 0, zoom: 2 }, node, { width: 1000, height: 600 }),
    ).toEqual({ x: 500 - 1400, y: 0, zoom: 2 });
  });

  it('moves only along the axis the node is out of view on', () => {
    expect(
      // Panned up so the node's top is 50px above the canvas.
      panToReveal({ x: 0, y: -150, zoom: 1 }, node, {
        width: 1000,
        height: 600,
      }),
    ).toEqual({ x: 0, y: 300 - 130, zoom: 1 });
  });

  it('does nothing while the panel covers the whole canvas', () => {
    expect(panToReveal(viewport, node, { width: 0, height: 600 })).toBeNull();
  });
});
