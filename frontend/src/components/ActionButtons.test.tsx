import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
const chat = vi.hoisted(() => ({ id: 'chat-1' }));
vi.mock('react-redux', () => ({ useSelector: () => chat.id }));
vi.mock('./ProfileButton', () => ({ default: () => null }));
// Keeps the address it made, as the real dialog does.
vi.mock('../modals/ShareConversationModal', () => ({
  ShareConversationModal: ({ conversationId }: { conversationId: string }) => {
    const [address] = useState(`/share/${conversationId}`);
    return <output>{address}</output>;
  },
}));

import ActionButtons from './ActionButtons';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('ActionButtons', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    chat.id = 'chat-1';
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  it("starts the share dialog over for another chat, without the last one's link", () => {
    act(() => root.render(<ActionButtons />));
    act(() => container.querySelector('button')!.click());
    expect(container.querySelector('output')!.textContent).toBe(
      '/share/chat-1',
    );
    chat.id = 'chat-2';
    act(() => root.render(<ActionButtons />));
    expect(container.querySelector('output')!.textContent).toBe(
      '/share/chat-2',
    );
  });
});
