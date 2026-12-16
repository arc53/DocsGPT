import { describe, expect, it } from 'vitest';

import { splitAnswerBlocks } from './answerMarkdown';

const fence = (language: string, body: string): string =>
  `\`\`\`${language}\n${body}\n\`\`\``;

describe('splitAnswerBlocks chart fences', () => {
  it('cuts a closed chart fence out as a chart block', () => {
    const spec = '{"type":"bar","labels":["A"],"datasets":[{"data":[1]}]}';
    const blocks = splitAnswerBlocks(
      `Before\n\n${fence('chart', spec)}\n\nAfter`,
    );
    expect(blocks.map((block) => block.type)).toEqual([
      'markdown',
      'chart',
      'markdown',
    ]);
    expect(blocks[1]).toEqual({ type: 'chart', content: spec });
  });

  it('keeps a closed mermaid fence a mermaid block', () => {
    const blocks = splitAnswerBlocks(fence('mermaid', 'flowchart LR\nA --> B'));
    expect(blocks).toEqual([
      { type: 'mermaid', content: 'flowchart LR\nA --> B' },
    ]);
  });

  it('keeps top-level Mermaid and chart blocks when references are defined', () => {
    const link = '[report]: https://example.com/report';
    const footnote = '[^note]: More information.';
    const blocks = splitAnswerBlocks(
      [
        '[Read][report] and note[^note].',
        fence('mermaid', 'flowchart LR\nA --> B'),
        fence('chart', '{"type":"bar"}'),
        'Read [again][report].',
        link,
        footnote,
      ].join('\n\n'),
    );
    expect(blocks.map(({ type }) => type)).toEqual([
      'markdown',
      'mermaid',
      'chart',
      'markdown',
    ]);
    expect(blocks[0].content).toContain(link);
    expect(blocks[0].content).toContain(footnote);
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
