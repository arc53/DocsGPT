import { renderToStaticMarkup } from 'react-dom/server';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import { AgentCardSkeleton } from '../conversation/ChatLoadingSkeleton';
import SharedAgentCard from './SharedAgentCard';

describe('SharedAgentCard', () => {
  // Card surfaces: a summary of one agent is a thing, so it is a filled tile.
  it('is a filled tile', () => {
    const html = renderToStaticMarkup(
      <SharedAgentCard
        agent={
          { id: 'a1', name: 'Carrier FAQ', description: 'Answers' } as never
        }
      />,
    );
    expect(html).toContain('data-slot="card"');
    expect(html).toContain('data-variant="filled"');
  });

  // The chat beside an open side panel can be narrower than the card's 480px.
  it('never grows wider than its column', () => {
    const card = <SharedAgentCard agent={{ id: 'a1', name: 'A' } as never} />;
    for (const node of [card, <AgentCardSkeleton key="loading" />])
      expect(renderToStaticMarkup(node)).toContain(
        'sm:min-w-[min(480px,100%)]',
      );
  });
});
