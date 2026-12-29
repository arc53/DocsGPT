import {
  frozeLastTime,
  rememberedHeight,
  rememberHeight,
  runBegins,
  runEnds,
  runIsGood,
  runsAreAlive,
} from './visualMemory';

beforeEach(() => {
  localStorage.clear();
  vi.useFakeTimers();
});
afterEach(() => vi.useRealTimers());

describe('heights', () => {
  it('gives the height of the nearest width', () => {
    rememberHeight('v', 676, 300);
    rememberHeight('v', 330, 500);
    rememberHeight('v', 680, 310); // the same width, but for a scrollbar
    expect(rememberedHeight('v', 676)).toBe(310);
    expect(rememberedHeight('v', 400)).toBe(500);
    expect(rememberedHeight('other', 676)).toBeUndefined();
  });

  it('keeps the 200 visuals seen last', () => {
    for (let i = 0; i < 300; i++) rememberHeight(`v${i}`, 676, 100);
    expect(rememberedHeight('v99', 676)).toBeUndefined();
    expect(rememberedHeight('v100', 676)).toBe(100);
  });

  it('starts anew when what is stored is broken', () => {
    localStorage.setItem('visualHeights', '{broken');
    expect(rememberedHeight('v', 676)).toBeUndefined();
  });
});

describe('runs', () => {
  const tabFreezes = () => vi.advanceTimersByTime(60_000);

  it('holds a visual back that froze its tab at the start', () => {
    runBegins('v');
    expect(frozeLastTime('v')).toBe(false); // another tab may have it open
    tabFreezes();
    expect(frozeLastTime('v')).toBe(true);
  });

  it('forgives one freeze after a good start', () => {
    runBegins('v');
    runIsGood('v');
    tabFreezes();
    expect(frozeLastTime('v')).toBe(false);
    runBegins('v');
    runIsGood('v');
    tabFreezes();
    expect(frozeLastTime('v')).toBe(true);
  });

  it('forgets a visual that ended well', () => {
    runBegins('v');
    runEnds('v', 5000);
    tabFreezes();
    expect(frozeLastTime('v')).toBe(false);
    expect(localStorage.getItem('visualRuns')).toBe('{}');
  });

  it('knows that an open tab is alive', () => {
    runBegins('v');
    tabFreezes();
    runsAreAlive(['v']);
    expect(frozeLastTime('v')).toBe(false);
  });
});
