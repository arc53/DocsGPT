import { describe, expect, it } from 'vitest';

import { duplicateSourceOf } from './duplicateSource';

describe('duplicateSourceOf', () => {
  it('reads the source a refused selection already is', () => {
    expect(
      duplicateSourceOf({
        success: false,
        code: 'duplicate_source',
        error: 'This is already a source: "Handbook".',
        source: { id: 's-1', name: 'Handbook', type: 'connector:file' },
      }),
    ).toEqual({ id: 's-1', name: 'Handbook', type: 'connector:file' });
  });

  it('reads one without a type or a name', () => {
    expect(
      duplicateSourceOf({ code: 'duplicate_source', source: { id: 's-1' } }),
    ).toEqual({ id: 's-1', name: '' });
  });

  it.each([
    null,
    undefined,
    'duplicate_source',
    { code: 'too_big_estimated', source: { id: 's-1' } },
    { code: 'duplicate_source' },
    { code: 'duplicate_source', source: { name: 'Handbook' } },
    { code: 'duplicate_source', source: { id: 7 } },
  ])('is null for any other answer (%j)', (data) => {
    expect(duplicateSourceOf(data)).toBeNull();
  });
});
