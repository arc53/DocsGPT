import { healStreamingMarkdown, isWritingDiagram } from './answerMarkdown';

describe('a diagram that is being written', () => {
  it.each(['```mermaid', '```mermaid\ngraph TD', '~~~ mermaid\ngraph TD'])(
    'is held back: %j',
    (fence) => {
      expect(isWritingDiagram(`Here:\n${fence}`)).toBe(true);
      expect(healStreamingMarkdown(`Here:\n${fence}`)).toBe('Here:\n');
    },
  );

  it.each([
    '```mermaid``` starts a diagram.',
    '```mermaid``` starts a diagram.\nAnd `x` is code.',
    '```mermaid\ngraph TD\n```\nDone',
    '```mermaid-example\ngraph TD',
  ])('is not one in %j', (answer) => {
    expect(isWritingDiagram(answer)).toBe(false);
    expect(healStreamingMarkdown(answer)).toBe(answer);
  });

  it('is looked for in no time in a long line of backticks', () => {
    const started = performance.now();
    isWritingDiagram(`mermaid\n${'`'.repeat(50_000)}a\``);
    expect(performance.now() - started).toBeLessThan(400);
  });
});
