import { fetchLevel, folderFetchCounts, folderFetchLevel } from './fetchLevels';

describe('fetch levels', () => {
  it('a stale file is a warning, one failing 1–4 times info, a fetching one nothing', () => {
    expect(fetchLevel({ failures: 5, stale: true })).toBe('warning');
    expect(fetchLevel({ failures: 2, stale: false })).toBe('info');
    expect(fetchLevel({ failures: 0, stale: false })).toBeNull();
    expect(fetchLevel(undefined)).toBeNull();
  });

  it('counts the failing files under every folder above them', () => {
    const counts = folderFetchCounts(
      {
        'a/b/x.pdf': { failures: 6, stale: true },
        'a/y.pdf': { failures: 1, stale: false },
        'z.pdf': { failures: 9, stale: true },
        'a/gone.pdf': { failures: 9, stale: true },
      },
      new Set(['a/b/x.pdf', 'a/y.pdf', 'z.pdf']),
    );
    expect(counts.get('a')).toEqual({ failing: 1, retrying: 1 });
    expect(counts.get('a/b')).toEqual({ failing: 1, retrying: 0 });
    // A root file has no folder; a path the tree no longer holds counts nowhere.
    expect([...counts.keys()].sort()).toEqual(['a', 'a/b']);
  });

  it('a folder takes its worst file', () => {
    expect(folderFetchLevel({ failing: 1, retrying: 3 })).toBe('warning');
    expect(folderFetchLevel({ failing: 0, retrying: 1 })).toBe('info');
    expect(folderFetchLevel({ failing: 0, retrying: 0 })).toBeNull();
    expect(folderFetchLevel(undefined)).toBeNull();
  });
});
