import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, useLocation } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const service = vi.hoisted(() => ({
  getSinglePrompt: vi.fn(),
  updatePrompt: vi.fn(),
  createPrompt: vi.fn(),
  getPrompts: vi.fn(),
  getUserTools: vi.fn(),
}));
vi.mock('../api/services/userService', () => ({ default: service }));

import type { Prompt } from '../models/misc';
import actionToastReducer from '../notifications/actionToastSlice';
import { initChatPrompt } from '../preferences/chatPrompt';
import preferenceReducer, {
  setPrompts,
  setToken,
} from '../preferences/preferenceSlice';
import { setRequestWorkspace } from '../workspace/requestWorkspace';
import {
  type PromptViewOptions,
  type PromptViewRenderOptions,
  type PromptViewState,
  usePromptView,
} from './usePromptView';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const response = (body: unknown) =>
  Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });

const own: Prompt = {
  id: 'p1',
  name: 'Support reply',
  type: 'private',
  access: 'owner',
  allowed_actions: ['edit'],
  used_by: { agents: [], others: 2 },
};

describe('usePromptView', () => {
  let container: HTMLDivElement;
  let root: Root;
  let store: ReturnType<typeof makeStore>;
  const current = {
    view: null as PromptViewState | null,
    state: null as unknown,
  };

  function makeStore() {
    return configureStore({
      reducer: {
        preference: preferenceReducer,
        actionToast: actionToastReducer,
      },
    });
  }

  function Host({
    options,
    renderOptions,
  }: {
    options: Partial<PromptViewOptions>;
    renderOptions?: Partial<PromptViewRenderOptions>;
  }) {
    const location = useLocation();
    current.state = location.state;
    const view = usePromptView({ prompts: [own], ...options });
    current.view = view;
    return (
      <>
        {view.render({ parentLabel: 'People Ops answer', ...renderOptions })}
        {view.renderDialog()}
      </>
    );
  }

  const mount = async (
    options: Partial<PromptViewOptions> = {},
    renderOptions?: Partial<PromptViewRenderOptions>,
  ) =>
    act(async () =>
      root.render(
        <Provider store={store}>
          <MemoryRouter>
            <Host options={options} renderOptions={renderOptions} />
          </MemoryRouter>
        </Provider>,
      ),
    );

  beforeEach(() => {
    Object.values(service).forEach((fn) => fn.mockReset());
    service.getSinglePrompt.mockImplementation(() =>
      response({ content: 'Answer from the wiki.', updated_at: 'v1' }),
    );
    service.getPrompts.mockImplementation(() => response([own]));
    service.getUserTools.mockImplementation(() => response({ tools: [] }));
    store = makeStore();
    store.dispatch(setToken('tok'));
    store.dispatch(setPrompts([own]));
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    setRequestWorkspace('personal', 0);
    container.remove();
    document.body.innerHTML = '';
  });

  const view = () => current.view!;
  const crumb = () =>
    Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent === 'People Ops answer',
    )!;

  it('draws the view where the host puts it, with no history entry by default', async () => {
    const onClose = vi.fn();
    await mount({ onClose });
    expect(container.querySelector('[data-slot="prompt-view"]')).toBeNull();
    await act(async () => view().openPrompt(own));
    expect(view().open).toBe(true);
    expect(container.querySelector('[data-slot="prompt-view"]')).not.toBeNull();
    expect(current.state).toBeNull();
    await act(async () => crumb().click());
    expect(view().open).toBe(false);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  const nextFrame = () =>
    act(() => new Promise((resolve) => requestAnimationFrame(resolve)));

  // The picker's Edit unmounts as the view takes its place: focus would
  // drop to the page.
  it('takes focus as it opens when the opener took it along', async () => {
    await mount();
    await act(async () => view().openPrompt(own));
    await nextFrame();
    expect(document.activeElement).toBe(crumb());

    await act(async () => crumb().click());
    await act(async () => view().addPrompt());
    await nextFrame();
    expect(document.activeElement).toBe(container.querySelector('input'));
  });

  it('leaves focus where it is when it is still on the page', async () => {
    await mount();
    const composer = document.createElement('textarea');
    document.body.appendChild(composer);
    composer.focus();
    await act(async () => view().addPrompt());
    await nextFrame();
    expect(document.activeElement).toBe(composer);
  });

  it('offers Duplicate on a built-in prompt, which opens its copy to edit', async () => {
    const builtIn: Prompt = { id: 'default', name: 'default', type: 'public' };
    await mount({ prompts: [own, builtIn] });
    await act(async () => view().openPrompt(builtIn));
    expect(view().detail.readOnly).toBe(true);
    expect(container.textContent).toContain('modals.prompts.viewDescription');
    const duplicate = () =>
      Array.from(container.querySelectorAll('button')).find(
        (button) => button.textContent === 'settings.prompts.duplicate',
      );
    expect(duplicate()).toBeDefined();
    duplicate()!.focus();
    await act(async () => duplicate()!.click());
    expect(view().detail.target).toEqual({
      kind: 'new',
      copyOf: 'default',
      draft: false,
    });
    expect(view().detail.readOnly).toBe(false);
    expect(view().detail.content).toBe('Answer from the wiki.');
    expect(duplicate()).toBeUndefined();
    expect(container.textContent).toContain(
      'modals.prompts.duplicateDescription',
    );
    // Duplicate went with the read-only view: the copy's name takes focus.
    await nextFrame();
    expect(document.activeElement).toBe(container.querySelector('input'));
  });

  it('has no Duplicate on a prompt the caller can edit', async () => {
    await mount();
    await act(async () => view().openPrompt(own));
    expect(container.textContent).not.toContain('settings.prompts.duplicate');
  });

  it('pushes a history entry with `history`', async () => {
    await mount({ history: true });
    await act(async () => view().openPrompt(own));
    expect(current.state).toEqual({ promptView: true });
  });

  it('asks before leaving unsaved text, unless the host keeps it', async () => {
    await mount();
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setContent('Changed.'));
    let left = true;
    await act(async () => {
      left = view().leave();
    });
    expect(left).toBe(false);
    expect(view().open).toBe(true);
    expect(document.body.textContent).toContain(
      'components.unsavedChanges.dontSave',
    );

    await mount({ onLeave: () => true });
    await act(async () => {
      left = view().leave();
    });
    expect(left).toBe(true);
    expect(view().open).toBe(false);
  });

  // A host leaving the view for somewhere else (closing its panel,
  // opening another step) goes on once the view is left, never after the
  // user chose to stay.
  it('goes on with what the host asked once the view is left', async () => {
    service.updatePrompt.mockImplementation(() =>
      response({ success: true, updated_at: 'v2' }),
    );
    await mount();
    const next = vi.fn();
    await act(async () => view().openPrompt(own));
    let left = false;
    await act(async () => {
      left = view().leave(false, next);
    });
    expect(left).toBe(true);
    expect(view().open).toBe(false);
    expect(next).toHaveBeenCalledTimes(1);

    // Unsaved text asks; staying drops the host's next step.
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setContent('Changed.'));
    await act(async () => {
      left = view().leave(false, next);
    });
    expect(left).toBe(false);
    expect(next).toHaveBeenCalledTimes(1);
    await act(async () => {
      document.body.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });
    expect(document.body.textContent).not.toContain(
      'components.unsavedChanges.dontSave',
    );
    expect(view().open).toBe(true);
    await act(async () => {
      await view().detail.save();
    });
    expect(view().open).toBe(false);
    expect(next).toHaveBeenCalledTimes(1);
  });

  it('asks with a question title and stays on Cancel', async () => {
    await mount();
    const next = vi.fn();
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setContent('Changed.'));
    await act(async () => {
      view().leave(false, next);
    });
    const dialog = document.body.querySelector('[role="dialog"]')!;
    expect(dialog.querySelector('h2')?.textContent).toBe(
      'components.unsavedChanges.saveTitle',
    );
    expect(dialog.textContent).toContain(
      'components.unsavedChanges.saveDescriptionNamed',
    );
    const buttons = Array.from(dialog.querySelectorAll('button')).map(
      (button) => button.textContent,
    );
    expect(buttons).toEqual(
      expect.arrayContaining([
        'components.unsavedChanges.dontSave',
        'cancel',
        'components.unsavedChanges.save',
      ]),
    );
    const cancel = Array.from(dialog.querySelectorAll('button')).find(
      (button) => button.textContent === 'cancel',
    )!;
    await act(async () => cancel.click());
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
    expect(view().open).toBe(true);
    expect(view().detail.content).toBe('Changed.');
    expect(next).not.toHaveBeenCalled();
  });

  it("goes on after Don't save", async () => {
    await mount();
    const next = vi.fn();
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setContent('Changed.'));
    await act(async () => {
      view().leave(false, next);
    });
    const discard = Array.from(document.body.querySelectorAll('button')).find(
      (button) => button.textContent === 'components.unsavedChanges.dontSave',
    )!;
    await act(async () => discard.click());
    expect(view().open).toBe(false);
    expect(next).toHaveBeenCalledTimes(1);
  });

  it('names the agents that use the prompt with showUsedBy', async () => {
    await mount({}, { showUsedBy: true });
    await act(async () => view().openPrompt(own));
    expect(container.textContent).toContain('settings.usage.agentsShort');
    await mount();
    expect(container.textContent).not.toContain('settings.usage.agentsShort');
  });

  it('keeps the list current, tells the host and closes on save', async () => {
    const onSaved = vi.fn();
    service.updatePrompt.mockImplementation(() =>
      response({ success: true, updated_at: 'v2' }),
    );
    // The list is read again after a save; it hasn't answered yet.
    service.getPrompts.mockImplementation(() => new Promise(() => undefined));
    await mount({ onSaved });
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setName('Support reply v2'));
    await act(async () => {
      await view().detail.save();
    });
    expect(onSaved).toHaveBeenCalledWith({
      id: 'p1',
      name: 'Support reply v2',
      created: false,
      listed: own,
    });
    expect(view().open).toBe(false);
    expect(store.getState().preference.prompts[0].name).toBe(
      'Support reply v2',
    );
    expect(service.getPrompts).toHaveBeenCalledTimes(1);
  });

  it('reports a new prompt as created, filed in the given folder', async () => {
    const onSaved = vi.fn();
    service.createPrompt.mockImplementation(() =>
      response({ id: 'p9', updated_at: 'v1' }),
    );
    await mount({ onSaved, folderId: 'f1' });
    await act(async () => view().addPrompt());
    await act(async () => view().detail.setName('Step prompt'));
    await act(async () => view().detail.setContent('Route the request.'));
    await act(async () => {
      await view().detail.save();
    });
    expect(service.createPrompt).toHaveBeenCalledWith(
      { name: 'Step prompt', content: 'Route the request.', folder_id: 'f1' },
      'tok',
    );
    expect(onSaved).toHaveBeenCalledWith({
      id: 'p9',
      name: 'Step prompt',
      created: true,
      listed: undefined,
    });
  });

  // Save as prompt on a workflow step: the step's text, ready to name.
  it('opens a new prompt holding the text it is given', async () => {
    await mount();
    await act(async () =>
      view().addPrompt({ name: 'Triage', content: 'Route the request.' }),
    );
    expect(view().detail.target).toEqual({
      kind: 'new',
      copyOf: null,
      draft: false,
    });
    expect(view().detail.name).toBe('Triage');
    expect(view().detail.content).toBe('Route the request.');
    // Nothing typed in the view yet: leaving it asks nothing.
    expect(view().dirty).toBe(false);
  });

  it('draws a warning above the fields when the host gives one', async () => {
    await mount({}, { warning: <p data-testid="warning">Shared</p> });
    await act(async () => view().openPrompt(own));
    expect(container.querySelector('[data-testid="warning"]')).not.toBeNull();
  });

  const other: Prompt = { ...own, id: 'p2', name: 'Escalation' };
  const deferred = <T,>() => {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((r) => (resolve = r));
    return { promise, resolve };
  };
  const okResponse = (body: unknown) => ({
    ok: true,
    status: 200,
    json: () => Promise.resolve(body),
  });
  const dialogShown = () =>
    document.body.querySelector('[role="dialog"]') !== null;

  // Save, then the crumb before the save lands: the view asks (the text is
  // still unsaved), and the save closing the view takes the question along.
  it('drops the leave question when a save closes the view', async () => {
    const pending = deferred<unknown>();
    service.updatePrompt.mockImplementation(() => pending.promise);
    await mount({ prompts: [own, other] });
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setContent('Changed.'));
    let saving!: Promise<unknown>;
    await act(async () => {
      saving = view().detail.save();
    });
    await act(async () => crumb().click());
    expect(dialogShown()).toBe(true);
    await act(async () => {
      pending.resolve(okResponse({ success: true, updated_at: 'v2' }));
      await saving;
    });
    expect(view().open).toBe(false);
    expect(dialogShown()).toBe(false);
    // Nor does it come back with the next opening.
    await act(async () => view().openPrompt(other));
    expect(dialogShown()).toBe(false);
  });

  it('locks the text while a save runs', async () => {
    const pending = deferred<unknown>();
    service.updatePrompt.mockImplementation(() => pending.promise);
    await mount();
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setContent('First edit.'));
    const textarea = () => container.querySelector('textarea')!;
    expect(textarea().readOnly).toBe(false);
    let saving!: Promise<unknown>;
    await act(async () => {
      saving = view().detail.save();
    });
    expect(view().detail.saving).toBe(true);
    expect(textarea().readOnly).toBe(true);
    await act(async () => {
      pending.resolve(okResponse({ success: true, updated_at: 'v2' }));
      await saving;
    });
    expect(service.updatePrompt.mock.calls[0][0].content).toBe('First edit.');
  });

  // Saved, left and another prompt opened before the save landed: the save
  // still reaches the list, but the prompt open now stays, as does where
  // its leave question goes.
  it('keeps a prompt opened while an earlier save runs', async () => {
    const onSaved = vi.fn();
    const pending = deferred<unknown>();
    service.updatePrompt.mockImplementation(() => pending.promise);
    await mount({ prompts: [own, other], onSaved });
    await act(async () => view().openPrompt(own));
    let saving!: Promise<unknown>;
    await act(async () => {
      saving = view().detail.save();
    });
    // Nothing changed: the crumb closes at once.
    await act(async () => crumb().click());
    expect(view().open).toBe(false);
    await act(async () => view().openPrompt(other));
    await act(async () => view().detail.setContent('B work in progress.'));
    const next = vi.fn();
    await act(async () => {
      view().leave(false, next);
    });
    expect(dialogShown()).toBe(true);
    service.getPrompts.mockClear();
    await act(async () => {
      pending.resolve(okResponse({ success: true, updated_at: 'v2' }));
      await saving;
    });
    expect(view().open).toBe(true);
    expect(view().detail.target).toEqual({ kind: 'edit', prompt: other });
    expect(view().detail.content).toBe('B work in progress.');
    expect(view().dirty).toBe(true);
    expect(next).not.toHaveBeenCalled();
    expect(dialogShown()).toBe(true);
    expect(onSaved).not.toHaveBeenCalled();
    expect(service.getPrompts).toHaveBeenCalledTimes(1);
  });

  // A save sent in Personal lands after a switch to a team: the list it
  // would write is Personal's, and the team's list (and through it the
  // team's chat prompt) must stay.
  it("keeps another workspace's list when a save lands after a switch", async () => {
    const pending = deferred<unknown>();
    service.updatePrompt.mockImplementation(() => pending.promise);
    service.getPrompts.mockImplementation(() => new Promise(() => undefined));
    await mount();
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setName('Support reply v2'));
    let saving!: Promise<unknown>;
    await act(async () => {
      saving = view().detail.save();
    });
    const teamPrompt: Prompt = {
      id: 't1-p',
      name: 'Team reply',
      type: 'private',
    };
    setRequestWorkspace('t1', 1);
    await act(async () => {
      store.dispatch(setPrompts([teamPrompt]));
    });
    await act(async () => {
      pending.resolve(okResponse({ success: true, updated_at: 'v2' }));
      await saving;
    });
    expect(store.getState().preference.prompts).toEqual([teamPrompt]);
  });

  // Two saves inside one round trip: the first save's reload answers last,
  // with the list from before the second save. The later read wins.
  it('keeps the newer list when reloads answer out of order', async () => {
    service.updatePrompt.mockImplementation(() =>
      response({ success: true, updated_at: 'v2' }),
    );
    const reloads: ReturnType<typeof deferred<unknown>>[] = [];
    service.getPrompts.mockImplementation(() => {
      const reload = deferred<unknown>();
      reloads.push(reload);
      return reload.promise;
    });
    await mount({ prompts: [own, other] });
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setName('Support reply v2'));
    await act(async () => {
      await view().detail.save();
    });
    await act(async () => view().openPrompt(other));
    await act(async () => view().detail.setName('Escalation v2'));
    await act(async () => {
      await view().detail.save();
    });
    expect(reloads).toHaveLength(2);
    const older = [{ ...own, name: 'Support reply v2' }, other];
    const newer = [
      { ...own, name: 'Support reply v2' },
      { ...other, name: 'Escalation v2' },
    ];
    await act(async () => reloads[1].resolve(okResponse(newer)));
    await act(async () => reloads[0].resolve(okResponse(older)));
    expect(
      store.getState().preference.prompts.map((prompt) => prompt.name),
    ).toEqual(['Support reply v2', 'Escalation v2']);
  });

  // The start-up load and a save's reload answer in the same tick: the
  // start-up load reaches the store a step later, with the older list.
  it("keeps a save's reload over a start-up load that answers alongside it", async () => {
    service.updatePrompt.mockImplementation(() =>
      response({ success: true, updated_at: 'v2' }),
    );
    const loads: ReturnType<typeof deferred<unknown>>[] = [];
    service.getPrompts.mockImplementation(() => {
      const load = deferred<unknown>();
      loads.push(load);
      return load.promise;
    });
    await mount();
    const start = store.dispatch(
      initChatPrompt('tok', { signedOut: true, cancelled: () => false }),
    );
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setName('Support reply v2'));
    await act(async () => {
      await view().detail.save();
    });
    expect(loads).toHaveLength(2);
    // Both bodies are read once the gate opens, in one microtask.
    const gate = deferred<void>();
    const reply = (list: Prompt[]) => ({
      ok: true,
      status: 200,
      json: () => gate.promise.then(() => list),
    });
    await act(async () => {
      loads[0].resolve(reply([own]));
      loads[1].resolve(reply([{ ...own, name: 'Support reply v2' }]));
    });
    await act(async () => {
      gate.resolve();
      await start;
    });
    expect(
      store.getState().preference.prompts.map((prompt) => prompt.name),
    ).toEqual(['Support reply v2']);
  });

  // Save and leave runs to its end: staying (Cancel, Escape) or leaving
  // without saving can't be chosen meanwhile, as the save then leaves.
  it('holds the leave question while Save and leave runs', async () => {
    const pending = deferred<unknown>();
    service.updatePrompt.mockImplementation(() => pending.promise);
    await mount();
    await act(async () => view().openPrompt(own));
    await act(async () => view().detail.setContent('Changed.'));
    await act(async () => crumb().click());
    const button = (label: string) =>
      Array.from(document.body.querySelectorAll('button')).find(
        (b) => b.textContent === label,
      )!;
    await act(async () => button('components.unsavedChanges.save').click());
    expect(view().detail.saving).toBe(true);
    expect(button('cancel').disabled).toBe(true);
    expect(button('components.unsavedChanges.dontSave').disabled).toBe(true);
    await act(async () => {
      document.body.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });
    expect(dialogShown()).toBe(true);
    await act(async () => {
      pending.resolve(okResponse({ success: true, updated_at: 'v2' }));
    });
    expect(view().open).toBe(false);
    expect(dialogShown()).toBe(false);
  });
});
