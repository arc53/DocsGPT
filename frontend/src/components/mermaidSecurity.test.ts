// @ts-expect-error -- the app has no Node types, and Vitest empties CSS imports
import { readFileSync } from 'node:fs';

import mermaid from 'mermaid';

import { initializeSecureMermaid } from './mermaidSecurity';

describe('initializeSecureMermaid', () => {
  beforeEach(() => {
    document.body.replaceChildren();
    const tokens = document.createElement('style');
    tokens.textContent = readFileSync('src/index.css', 'utf8');
    document.head.replaceChildren(tokens);
  });

  it('ignores security-level downgrade attempts in init directives', async () => {
    initializeSecureMermaid(false);
    const storedPayload = [
      '%%{init: {"securityLevel":"loose"}}%%',
      'flowchart LR',
      '  A[Click me]',
      '  click A "javascript:alert(document.domain)"',
    ].join('\n');

    const parsed = await mermaid.parse(storedPayload);

    expect(parsed).toMatchObject({ diagramType: 'flowchart-v2' });
    expect(mermaid.mermaidAPI.getConfig().securityLevel).toBe('strict');
  });

  it('keeps our look when a drawing brings its own', async () => {
    initializeSecureMermaid(false);
    const before = mermaid.mermaidAPI.getConfig();

    await mermaid.parse(
      [
        "%%{init: {'theme':'forest','look':'handDrawn','themeCSS':'.node{opacity:0}','themeVariables':{'primaryColor':'#ff0000'},'sequence':{'messageFontFamily':'Courier'}}}%%",
        'flowchart LR',
        '  A --> B',
      ].join('\n'),
    );

    const after = mermaid.mermaidAPI.getConfig();
    expect(after.theme).toBe('base');
    expect(after.look).toBe('classic');
    expect(after.themeCSS).toBe(before.themeCSS);
    expect(after.themeVariables).toEqual(before.themeVariables);
    expect(after.sequence).toEqual(before.sequence);
  });

  it('continues to accept ordinary diagrams', async () => {
    initializeSecureMermaid(true);

    const parsed = await mermaid.parse(
      'flowchart LR\n  A[Start] --> B[Finish]',
    );

    expect(parsed).toMatchObject({ diagramType: 'flowchart-v2' });
    expect(mermaid.mermaidAPI.getConfig()).toMatchObject({
      theme: 'base',
      themeVariables: { darkMode: true },
    });
  });
});

it("keeps Mermaid's tooltip, which stays in the page, from making it taller", () => {
  const css = readFileSync('src/index.css', 'utf8');
  expect(css).toMatch(
    /\.mermaidTooltip \{\s+position: fixed !important;\s+top: 0;\s+left: 0;/,
  );
});
