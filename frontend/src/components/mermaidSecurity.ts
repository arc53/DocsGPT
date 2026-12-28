import mermaid, { type RenderResult } from 'mermaid';

import { lookKeys, mermaidTheme, recolour } from './mermaidTheme';

export type MermaidSecurityLevel = 'strict' | 'sandbox';

type MermaidRenderOptions = {
  id: string;
  code: string;
  isDarkTheme: boolean;
  securityLevel: MermaidSecurityLevel;
};

// Mermaid's own render queue does not snapshot its process-global config.
// Keep initialization and its matching render in one application-level task.
let renderQueue: Promise<void> = Promise.resolve();

/** Configure Mermaid immediately before one queued render. */
export function initializeSecureMermaid(
  isDarkTheme: boolean,
  securityLevel: MermaidSecurityLevel = 'strict',
): void {
  const defaults = mermaid.mermaidAPI.defaultConfig;
  mermaid.initialize({
    ...mermaidTheme(isDarkTheme),
    // Mermaid's own list, plus the look: a drawing can't change these.
    secure: [...(defaults.secure ?? []), ...lookKeys(defaults)],
    startOnLoad: false,
    securityLevel,
    suppressErrorRendering: true,
  });
}

/** Render untrusted Mermaid source with configuration isolated from other views. */
export function renderMermaidDiagram({
  id,
  code,
  isDarkTheme,
  securityLevel,
}: MermaidRenderOptions): Promise<RenderResult> {
  const render = async () => {
    // Mermaid measures the text, so our font has to be there first.
    await document.fonts?.load('14px Inter').catch(() => undefined);
    initializeSecureMermaid(isDarkTheme, securityLevel);
    const kind = mermaid.detectType(code);
    // It draws at the end of the page otherwise, which gets a scroll bar for that moment.
    const place = document.createElement('div');
    place.className = 'invisible fixed inset-0';
    document.body.append(place);
    try {
      return await mermaid.render(id, recolour(code, kind, isDarkTheme), place);
    } finally {
      place.remove();
    }
  };
  const result = renderQueue.then(render, render);
  renderQueue = result.then(
    () => undefined,
    () => undefined,
  );
  return result;
}
