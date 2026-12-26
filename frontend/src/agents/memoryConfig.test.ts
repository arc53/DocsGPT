import { describe, expect, it } from 'vitest';

import { sameAgent } from './analyticsConfig';
import { DEFAULT_MEMORY, memoryOf } from './memoryConfig';
import type { MemoryConfig } from './types';

describe('memoryOf', () => {
  it.each([undefined, null, {}])('reads %s as the defaults', (value) => {
    expect(memoryOf(value)).toEqual({
      update_after_conversation: false,
      save_before_compression: false,
      search: true,
    });
  });

  it('keeps each saved switch and drops unknown keys', () => {
    const stored = { search: false, other: 1 } as Partial<MemoryConfig>;
    expect(memoryOf(stored)).toEqual({ ...DEFAULT_MEMORY, search: false });
  });
});

it('an agent saved before memory settings has nothing to save', () => {
  expect(
    sameAgent({ config: {} }, { config: { memory: DEFAULT_MEMORY } }),
  ).toBe(true);
  expect(
    sameAgent(
      { config: {} },
      { config: { memory: { ...DEFAULT_MEMORY, search: false } } },
    ),
  ).toBe(false);
});
