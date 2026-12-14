import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import {
  MessageScroller,
  MessageScrollerButton,
  MessageScrollerContent,
  MessageScrollerProvider,
  MessageScrollerViewport,
} from './message-scroller';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('MessageScrollerButton', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  function renderButton(direction?: 'start' | 'end') {
    act(() => {
      root.render(
        <MessageScrollerProvider>
          <MessageScroller>
            <MessageScrollerViewport>
              <MessageScrollerContent />
            </MessageScrollerViewport>
            <MessageScrollerButton direction={direction} />
          </MessageScroller>
        </MessageScrollerProvider>,
      );
    });
    const button = container.querySelector(
      '[data-slot="message-scroller-button"]',
    );
    expect(button).not.toBeNull();
    expect(button?.getAttribute('data-variant')).toBe('outline');
    expect(button?.getAttribute('data-shape')).toBe('pill');
    return button as HTMLElement;
  }

  it('names the jump to the newest message through t()', () => {
    expect(renderButton().textContent).toBe('conversation.scrollToEnd');
  });

  it('names the jump to the oldest message through t()', () => {
    expect(renderButton('start').textContent).toBe(
      'conversation.scrollToStart',
    );
  });
});
