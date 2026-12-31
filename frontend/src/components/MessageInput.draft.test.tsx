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
// An upload that never answers: the test completes the file itself, as the
// server's ``attachment.completed`` event would.
vi.mock('./message-input/attachmentUpload', async (importOriginal) => ({
  ...(await importOriginal<
    typeof import('./message-input/attachmentUpload')
  >()),
  uploadAttachmentFile: () => new Promise(() => {}),
}));
// The file check can be held open, to change the chat while it runs.
vi.mock('../constants/fileUpload', async (importOriginal) => {
  const actual =
    await importOriginal<typeof import('../constants/fileUpload')>();
  return {
    ...actual,
    partitionAttachmentFiles: vi.fn(actual.partitionAttachmentFiles),
  };
});

import { partitionAttachmentFiles } from '../constants/fileUpload';
import connectorsReducer from '../connectors/connectorsSlice';
import chatToolsReducer from '../conversation/chatToolsSlice';
import notificationsReducer, {
  sseHealthChanged,
} from '../notifications/notificationsSlice';
import { prefSlice } from '../preferences/preferenceSlice';
import uploadReducer, {
  addAttachment,
  clearAttachments,
  updateAttachment,
  type Attachment,
} from '../upload/uploadSlice';
import MessageInput from './MessageInput';
import {
  composerDraftKey,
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

const tokenFor = (sub: string) =>
  `h.${btoa(JSON.stringify({ sub })).replace(/=+$/, '')}.s`;
const ana = tokenFor('ana');
const draftKey = (token: string | null, conversationId: string | null) =>
  composerDraftKey({ token, conversationId });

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

  // Picks a file in the composer; its upload starts and never finishes.
  const attachFile = async (name: string) => {
    const input = container.querySelector<HTMLInputElement>(
      'input[type="file"][multiple]',
    )!;
    Object.defineProperty(input, 'files', {
      value: [new File(['%PDF-1.4'], name, { type: 'application/pdf' })],
      configurable: true,
    });
    await act(async () => {
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
    // partitionAttachmentFiles sniffs the file asynchronously.
    await act(async () => {
      await vi.waitFor(() => expect(fileNames()).toContain(name));
    });
  };

  const completeUpload = async (name: string) => {
    const row = store
      .getState()
      .upload.attachments.find((a) => a.fileName === name)!;
    await act(async () => {
      store.dispatch(
        updateAttachment({
          id: row.id,
          updates: {
            status: 'completed',
            progress: 100,
            attachmentId: `srv-${name}`,
          },
        }),
      );
    });
  };

  const dropChipOn = async (targetName: string, sourceId: string) => {
    const chip = Array.from(
      container.querySelectorAll<HTMLElement>('[draggable="true"]'),
    ).find((el) => el.textContent?.includes(targetName))!;
    const drop = new Event('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(drop, 'dataTransfer', {
      value: { getData: () => sourceId, types: ['text/plain'], files: [] },
    });
    await act(async () => {
      chip.dispatchEvent(drop);
    });
  };

  const shownFileNames = () =>
    Array.from(container.querySelectorAll('[title]'))
      .map((el) => el.getAttribute('title'))
      .filter((title) => title?.endsWith('.pdf'));

  it('keeps each chat its own text and files across a switch', async () => {
    await render('chat-a', 'a');
    store.dispatch(addAttachment(att({ draftKey: 'chat-a' })));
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
    expect(store.getState().upload.attachments).toEqual([
      { ...att(), draftKey: 'chat-a' },
    ]);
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
    const newChat = draftKey(ana, null);
    const assigned = draftKey(ana, 'chat-new');
    await render(newChat, 'same');
    await type('Second question');

    // The new chat got its id; the composer stays mounted.
    await render(assigned, 'same');

    expect(textarea().value).toBe('Second question');
    expect(loadComposerDraft(newChat)).toBeNull();
    expect(loadComposerDraft(assigned)?.text).toBe('Second question');
  });

  it('keeps a file uploading in a new chat when the server assigns its id', async () => {
    const newChat = draftKey(ana, null);
    const assigned = draftKey(ana, 'chat-new');
    await render(newChat, 'same');
    await attachFile('big.pdf');

    await render(assigned, 'same');
    await completeUpload('big.pdf');

    expect(shownFileNames()).toEqual(['big.pdf']);
    expect(
      loadComposerDraft(assigned)?.attachments.map((a) => a.fileName),
    ).toEqual(['big.pdf']);
    expect(loadComposerDraft(newChat)).toBeNull();
  });

  it('keeps a file a new chat finished uploading when the server assigns its id', async () => {
    const newChat = draftKey(ana, null);
    const assigned = draftKey(ana, 'chat-new');
    await render(newChat, 'same');
    await attachFile('notes.pdf');
    await completeUpload('notes.pdf');

    await render(assigned, 'same');

    expect(shownFileNames()).toEqual(['notes.pdf']);
    expect(
      loadComposerDraft(assigned)?.attachments.map((a) => a.fileName),
    ).toEqual(['notes.pdf']);
    expect(loadComposerDraft(newChat)).toBeNull();
  });

  it('shows the other chat draft when the key changes to a chat that has one', async () => {
    const newChat = draftKey(ana, null);
    const other = draftKey(ana, 'chat-old');
    saveComposerDraft(other, 'Saved earlier', [att()]);
    await render(newChat, 'same');
    await type('Typed in the new chat');

    // A switch to a chat that starts with the same prompt keeps the
    // composer mounted, like a server-assigned id.
    await render(other, 'same');

    expect(textarea().value).toBe('Saved earlier');
    expect(fileNames()).toEqual(['notes.pdf']);
    expect(loadComposerDraft(other)?.text).toBe('Saved earlier');
    expect(loadComposerDraft(newChat)?.text).toBe('Typed in the new chat');
  });

  it('does not carry a draft to another reader, and keeps it for its own', async () => {
    const anaChat = draftKey(ana, 'chat-a');
    const signedOut = draftKey(null, 'chat-a');
    const benChat = draftKey(tokenFor('ben'), 'chat-a');
    await render(anaChat, 'same');
    store.dispatch(addAttachment(att({ draftKey: anaChat })));
    await type('Private note');

    // A 401 drops the token, then someone else signs in; no remount.
    await render(signedOut, 'same');
    expect(textarea().value).toBe('');
    expect(fileNames()).toEqual([]);
    await render(benChat, 'same');
    expect(textarea().value).toBe('');
    expect(fileNames()).toEqual([]);
    expect(loadComposerDraft(signedOut)).toBeNull();
    expect(loadComposerDraft(benChat)).toBeNull();

    // The first reader signs back in.
    await render(anaChat, 'same');
    expect(textarea().value).toBe('Private note');
    expect(fileNames()).toEqual(['notes.pdf']);
  });

  it('saves a file that finishes uploading after a switch in its own chat', async () => {
    const chatA = draftKey(ana, 'chat-a');
    const chatB = draftKey(ana, 'chat-b');
    await render(chatA, 'a');
    await attachFile('big.pdf');

    await render(chatB, 'b');
    // Still uploading for A: not shown in B.
    expect(shownFileNames()).toEqual([]);
    await completeUpload('big.pdf');

    expect(fileNames()).toEqual([]);
    expect(loadComposerDraft(chatB)).toBeNull();
    expect(
      loadComposerDraft(chatA)?.attachments.map((a) => a.fileName),
    ).toEqual(['big.pdf']);

    await render(chatA, 'a-again');
    expect(shownFileNames()).toEqual(['big.pdf']);
  });

  it('neither shows nor saves a file uploaded where no chat keeps drafts', async () => {
    const chatA = draftKey(ana, 'chat-a');
    await render(chatA, 'a');
    // An upload from an agent preview or a shared chat has no owner.
    store.dispatch(
      addAttachment(
        att({
          id: 'agent-1',
          fileName: 'agent.pdf',
          status: 'uploading',
          progress: 10,
          attachmentId: undefined,
        }),
      ),
    );
    await completeUpload('agent.pdf');
    await type('Question for A');

    expect(shownFileNames()).toEqual([]);
    expect(loadComposerDraft(chatA)?.attachments).toEqual([]);
  });

  it('keeps a finished file of another chat when its draft cannot be saved', async () => {
    const chatA = draftKey(ana, 'chat-a');
    const chatB = draftKey(ana, 'chat-b');
    await render(chatA, 'a');
    await attachFile('big.pdf');
    await render(chatB, 'b');

    const setItem = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new DOMException('full', 'QuotaExceededError');
    });
    await completeUpload('big.pdf');
    setItem.mockRestore();

    // Not saved, so not dropped: hidden here, back when A opens.
    expect(shownFileNames()).toEqual([]);
    expect(fileNames()).toEqual(['big.pdf']);
    await render(chatA, 'a-again');
    expect(shownFileNames()).toEqual(['big.pdf']);
  });

  it('keeps an unsaved file of a chat across further chat switches', async () => {
    const chatA = draftKey(ana, 'chat-a');
    const chatB = draftKey(ana, 'chat-b');
    const chatC = draftKey(ana, 'chat-c');
    await render(chatA, 'a');
    await attachFile('big.pdf');
    await render(chatB, 'b');

    const setItem = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new DOMException('full', 'QuotaExceededError');
    });
    await completeUpload('big.pdf');
    await render(chatC, 'c');
    setItem.mockRestore();

    expect(shownFileNames()).toEqual([]);
    await render(chatA, 'a-again');
    expect(shownFileNames()).toEqual(['big.pdf']);
  });

  it('keeps a new chat draft when its move to the assigned id cannot be saved', async () => {
    const newChat = draftKey(ana, null);
    const assigned = draftKey(ana, 'chat-new');
    await render(newChat, 'same');
    await attachFile('notes.pdf');
    await completeUpload('notes.pdf');
    await type('First question');
    expect(loadComposerDraft(newChat)?.attachments).toHaveLength(1);

    const setItem = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new DOMException('full', 'QuotaExceededError');
    });
    await render(assigned, 'same');
    setItem.mockRestore();

    // Nothing could be stored under the new id, so the old draft stays.
    expect(loadComposerDraft(newChat)?.text).toBe('First question');
    expect(
      loadComposerDraft(newChat)?.attachments.map((a) => a.fileName),
    ).toEqual(['notes.pdf']);
  });

  it('removes the new chat draft once a later save under the assigned id works', async () => {
    const newChat = draftKey(ana, null);
    const assigned = draftKey(ana, 'chat-new');
    await render(newChat, 'same');
    await type('First question');

    const setItem = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new DOMException('full', 'QuotaExceededError');
    });
    await render(assigned, 'same');
    setItem.mockRestore();
    expect(loadComposerDraft(newChat)?.text).toBe('First question');

    await type('First question, edited');

    expect(loadComposerDraft(assigned)?.text).toBe('First question, edited');
    // A later new chat must not bring back the moved draft.
    expect(loadComposerDraft(newChat)).toBeNull();
  });

  it('does not hold a send for a file another chat is uploading', async () => {
    await render(draftKey(ana, 'chat-a'), 'a');
    await attachFile('big.pdf');

    await render(draftKey(ana, 'chat-b'), 'b');
    await type('Question for B');
    await pressEnter();

    expect(onSubmit).toHaveBeenCalledWith('Question for B');
  });

  it('shows a file that finishes uploading in its own chat, as before', async () => {
    const chatA = draftKey(ana, 'chat-a');
    await render(chatA, 'a');
    await attachFile('big.pdf');
    await completeUpload('big.pdf');

    expect(shownFileNames()).toEqual(['big.pdf']);
    expect(
      loadComposerDraft(chatA)?.attachments.map((a) => a.fileName),
    ).toEqual(['big.pdf']);
  });

  it('reorders this chat files when another chat upload sits before them', async () => {
    const chatB = draftKey(ana, 'chat-b');
    await render(chatB, 'b');
    store.dispatch(
      addAttachment(
        att({
          id: 'other',
          fileName: 'other.pdf',
          status: 'uploading',
          draftKey: draftKey(ana, 'chat-a'),
        }),
      ),
    );
    store.dispatch(
      addAttachment(att({ id: 'b-1', fileName: 'first.pdf', draftKey: chatB })),
    );
    store.dispatch(
      addAttachment(
        att({ id: 'b-2', fileName: 'second.pdf', draftKey: chatB }),
      ),
    );
    await render(chatB, 'b');
    expect(shownFileNames()).toEqual(['first.pdf', 'second.pdf']);

    await dropChipOn('first.pdf', 'b-2');

    expect(shownFileNames()).toEqual(['second.pdf', 'first.pdf']);
  });

  it('does not send a queued message into the draft opened in its place', async () => {
    const anaChat = draftKey(ana, 'chat-a');
    const benChat = draftKey(tokenFor('ben'), 'chat-a');
    await render(anaChat, 'same');
    await attachFile('big.pdf');
    await type('Queued for ana');
    await pressEnter();
    expect(onSubmit).not.toHaveBeenCalled();

    // Another reader signs in while the send waits for the upload.
    await render(benChat, 'same');

    expect(onSubmit).not.toHaveBeenCalled();
    expect(textarea().value).toBe('');
    expect(loadComposerDraft(anaChat)?.text).toBe('Queued for ana');
  });

  it('keeps a queued message when a new chat gets its id', async () => {
    const newChat = draftKey(ana, null);
    const assigned = draftKey(ana, 'chat-new');
    await render(newChat, 'same');
    await attachFile('big.pdf');
    await type('Second question');
    await pressEnter();

    await render(assigned, 'same');
    expect(onSubmit).not.toHaveBeenCalled();
    await completeUpload('big.pdf');

    expect(onSubmit).toHaveBeenCalledWith('Second question');
  });

  it('gives a file checked while the new chat got its id to that chat', async () => {
    const newChat = draftKey(ana, null);
    const assigned = draftKey(ana, 'chat-new');
    let finishCheck: (() => void) | undefined;
    vi.mocked(partitionAttachmentFiles).mockImplementationOnce(
      (files) =>
        new Promise((resolve) => {
          finishCheck = () => resolve({ supported: files, unsupported: [] });
        }),
    );
    await render(newChat, 'same');
    const input = container.querySelector<HTMLInputElement>(
      'input[type="file"][multiple]',
    )!;
    Object.defineProperty(input, 'files', {
      value: [new File(['%PDF-1.4'], 'late.pdf', { type: 'application/pdf' })],
      configurable: true,
    });
    await act(async () => {
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await act(async () => {
      await vi.waitFor(() => expect(finishCheck).toBeDefined());
    });

    // The server assigns the id while the file is being checked.
    await render(assigned, 'same');
    await act(async () => finishCheck!());
    await act(async () => {
      await vi.waitFor(() => expect(fileNames()).toContain('late.pdf'));
    });

    expect(shownFileNames()).toEqual(['late.pdf']);
    await completeUpload('late.pdf');
    expect(
      loadComposerDraft(assigned)?.attachments.map((a) => a.fileName),
    ).toEqual(['late.pdf']);
  });
});
