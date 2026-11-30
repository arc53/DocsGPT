import { configureStore } from '@reduxjs/toolkit';
import { act, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('../upload/Upload', () => ({ default: () => null }));
vi.mock('../modals/AddToolModal', () => ({ default: () => null }));
vi.mock('../connectors/SignInAgainNotice', () => ({
  default: () => null,
  useSignInAgain: () => ({ reconnect: vi.fn(), modals: null }),
}));

import connectorsReducer from '../connectors/connectorsSlice';
import chatToolsReducer from '../conversation/chatToolsSlice';
import notificationsReducer, {
  sseHealthChanged,
} from '../notifications/notificationsSlice';
import { prefSlice } from '../preferences/preferenceSlice';
import uploadReducer, {
  addAttachment,
  clearAttachments,
  type Attachment,
} from '../upload/uploadSlice';
import MessageInput from './MessageInput';
import {
  loadComposerDraft,
  saveComposerDraft,
} from './message-input/composerDraft';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const makeStore = () =>
  configureStore({
    reducer: {
      preference: prefSlice.reducer,
      upload: uploadReducer,
      notifications: notificationsReducer,
      connectors: connectorsReducer,
      chatTools: chatToolsReducer,
    },
  });

const att = (over: Partial<Attachment> = {}): Attachment => ({
  id: 'a-1',
  fileName: 'notes.pdf',
  progress: 100,
  status: 'completed',
  taskId: 't1',
  attachmentId: 'srv-1',
  ...over,
});

describe('MessageInput draft', () => {
  let container: HTMLDivElement;
  let root: Root;
  let store: ReturnType<typeof makeStore>;
  let onSubmit: ReturnType<typeof vi.fn<(text: string) => void>>;

  beforeEach(() => {
    localStorage.clear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    store = makeStore();
    store.dispatch(sseHealthChanged('healthy'));
    // The chat page clears the sent files itself after a send.
    onSubmit = vi.fn<(text: string) => void>(() => {
      store.dispatch(clearAttachments());
    });
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  // Switching chats remounts the composer with the new chat's key.
  const render = async (draftKey: string, mountKey: number | string) => {
    await act(async () => {
      root.render(
        <StrictMode>
          <MemoryRouter>
            <Provider store={store}>
              <MessageInput
                key={mountKey}
                draftKey={draftKey}
                onSubmit={onSubmit}
                loading={false}
                showSourceButton={false}
                showToolButton={false}
                autoFocus={false}
              />
            </Provider>
          </MemoryRouter>
        </StrictMode>,
      );
    });
  };

  const textarea = () =>
    container.querySelector<HTMLTextAreaElement>('#message-input')!;

  const type = async (text: string) => {
    const el = textarea();
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLTextAreaElement.prototype,
        'value',
      )!.set!;
      setter.call(el, text);
      el.dispatchEvent(new Event('input', { bubbles: true }));
    });
  };

  const pressEnter = async () => {
    await act(async () => {
      textarea().dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
  };

  const fileNames = () =>
    store.getState().upload.attachments.map((a) => a.fileName);

  it('keeps each chat its own text and files across a switch', async () => {
    await render('chat-a', 'a');
    store.dispatch(addAttachment(att()));
    await type('A long question about the report');

    await render('chat-b', 'b');
    expect(textarea().value).toBe('');
    expect(fileNames()).toEqual([]);
    await type('Something for B');

    await render('chat-a', 'a-again');
    expect(textarea().value).toBe('A long question about the report');
    expect(fileNames()).toEqual(['notes.pdf']);
    expect(loadComposerDraft('chat-b')?.text).toBe('Something for B');
    // B never stored A's file, even under StrictMode's double effects.
    expect(loadComposerDraft('chat-b')?.attachments).toEqual([]);
  });

  it('restores the draft after a reload', async () => {
    saveComposerDraft('chat-a', 'Half written', [att()]);

    await render('chat-a', 'a');

    expect(textarea().value).toBe('Half written');
    expect(store.getState().upload.attachments).toEqual([att()]);
  });

  it('keeps a file that is still uploading when the chat changes', async () => {
    await render('chat-a', 'a');
    store.dispatch(
      addAttachment(
        att({ id: 'up-1', fileName: 'big.pdf', status: 'uploading' }),
      ),
    );

    await render('chat-b', 'b');

    expect(fileNames()).toEqual(['big.pdf']);
    // It has no server id yet, so neither chat stores it.
    expect(loadComposerDraft('chat-a')).toBeNull();
  });

  it('clears the draft when the message is sent', async () => {
    await render('chat-a', 'a');
    store.dispatch(addAttachment(att()));
    await type('Send me');
    expect(loadComposerDraft('chat-a')?.text).toBe('Send me');

    await pressEnter();

    expect(onSubmit).toHaveBeenCalledWith('Send me');
    expect(loadComposerDraft('chat-a')).toBeNull();
  });

  it('moves a new chat draft to the id the server assigns', async () => {
    await render('new:', 'same');
    await type('Second question');

    // The new chat got its id; the composer stays mounted.
    await render('chat-new', 'same');

    expect(textarea().value).toBe('Second question');
    expect(loadComposerDraft('new:')).toBeNull();
    expect(loadComposerDraft('chat-new')?.text).toBe('Second question');
  });
});
