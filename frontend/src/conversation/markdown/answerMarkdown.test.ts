import { describe, expect, it } from 'vitest';

import { splitAnswerBlocks } from './answerMarkdown';

const fence = (language: string, body: string): string =>
  `\`\`\`${language}\n${body}\n\`\`\``;

describe('splitAnswerBlocks chart fences', () => {
  it('keeps a chart in the same document-level parse even before definitions', () => {
    const spec = '{"type":"bar","labels":["A"],"datasets":[{"data":[1]}]}';
    const content = `Before\n\n${fence('chart', spec)}\n\nAfter`;
    expect(splitAnswerBlocks(content)).toEqual([{ type: 'markdown', content }]);
  });

  it('keeps a Mermaid diagram in one parse before any later chart or definition', () => {
    const content = [
      'Before',
      fence('mermaid', 'flowchart LR\nA --> B'),
      'After',
    ].join('\n\n');
    expect(splitAnswerBlocks(content)).toEqual([{ type: 'markdown', content }]);
  });

  it('still splits ordinary prose into independently rendered blocks', () => {
    expect(splitAnswerBlocks('Before\n\nAfter')).toEqual([
      { type: 'markdown', content: 'Before' },
      { type: 'markdown', content: 'After' },
    ]);
  });

  it('keeps definitions and diagrams in one document-level parse', () => {
    const content = [
      '[Read][report] and note[^note].',
      fence('mermaid', 'flowchart LR\nA --> B'),
      fence('chart', '{"type":"bar"}'),
      'Read [again][report].',
      '[report]: https://example.com/report',
      '[^note]: More information.',
    ].join('\n\n');
    expect(splitAnswerBlocks(content)).toEqual([{ type: 'markdown', content }]);
  });

  it('does not turn another language fence into a chart', () => {
    const body = '{"type":"bar","labels":[],"datasets":[]}';
    const blocks = splitAnswerBlocks(fence('json', body));
    expect(blocks).toHaveLength(1);
    expect(blocks[0].type).toBe('markdown');
    expect(blocks[0].content).toContain(body);
  });

  it('leaves an unclosed chart fence in the markdown while it streams', () => {
    const blocks = splitAnswerBlocks(
      '```chart\n{"type":"bar","labels":["A"],"datasets":[{"data":[1]}]}',
    );
    expect(blocks).toHaveLength(1);
    expect(blocks[0].type).toBe('markdown');
  });

  it('does not treat an inner chart fence inside a longer fence as a block', () => {
    const blocks = splitAnswerBlocks(
      '````markdown\n```chart\n{"type":"bar"}\n```\n````',
    );
    expect(blocks).toHaveLength(1);
    expect(blocks[0].type).toBe('markdown');
  });

  it('does not close an outer chart with a blockquote-prefixed line', () => {
    const blocks = splitAnswerBlocks('```chart\n{"type":"bar"}\n> ```');
    expect(blocks.map(({ type }) => type)).toEqual(['markdown']);
  });
});
