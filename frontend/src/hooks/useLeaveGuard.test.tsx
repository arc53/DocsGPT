import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import {
  MemoryRouter,
  Route,
  Routes,
  Link,
  useLocation,
  useNavigate,
} from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import { type LeaveSave, useLeaveGuard } from './useLeaveGuard';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('useLeaveGuard', () => {
  let container: HTMLDivElement;
  let root: Root;
  const close = vi.fn();

  const beforeLeave = vi.fn();
  function Builder({ dirty, save }: { dirty: boolean; save?: LeaveSave }) {
    const { onNavigate, leaveTo, dialog } = useLeaveGuard(dirty, save);
    return (
      <>
        <Link to="/settings/tools" onClick={onNavigate(close)}>
          go
        </Link>
        <button type="button" onClick={() => leaveTo('/settings/connectors')}>
          browse
        </button>
        <button
          type="button"
          onClick={() => leaveTo('/settings/connectors', { beforeLeave })}
        >
          chat
        </button>
        {dialog}
      </>
    );
  }

  const render = (dirty: boolean, save?: LeaveSave) =>
    act(async () =>
      root.render(
        <MemoryRouter initialEntries={['/agents/new']}>
          <Routes>
            <Route
              path="/agents/new"
              element={<Builder dirty={dirty} save={save} />}
            />
            <Route path="/settings/tools" element={<p>tools page</p>} />
            <Route
              path="/settings/connectors"
              element={<p>connectors page</p>}
            />
          </Routes>
        </MemoryRouter>,
      ),
    );

  beforeEach(() => {
    close.mockClear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    document.body.innerHTML = '';
  });

  const link = () => container.querySelector('a')!;
  const dialog = () => document.querySelector('[role="dialog"]');
  const dialogButton = (label: string) =>
    Array.from(dialog()!.querySelectorAll('button')).find(
      (b) => b.textContent === label,
    )!;

  it('lets a link go when nothing is unsaved', async () => {
    await render(false);
    await act(async () => link().click());
    expect(close).toHaveBeenCalled();
    expect(container.textContent).toBe('tools page');
  });

  it('asks first when something is unsaved, and leaves on Leave', async () => {
    await render(true);
    await act(async () => link().click());
    // The picker closes either way; the page stays until the reader says.
    expect(close).toHaveBeenCalled();
    expect(container.textContent).toContain('go');
    expect(dialog()!.textContent).toContain(
      'components.unsavedChanges.leaveTitle',
    );
    expect(dialog()!.textContent).toContain(
      'components.unsavedChanges.leaveDescription',
    );
    await act(async () =>
      dialogButton('components.unsavedChanges.leave').click(),
    );
    expect(container.textContent).toBe('tools page');
  });

  it('stays on Cancel', async () => {
    await render(true);
    await act(async () => link().click());
    await act(async () => dialogButton('cancel').click());
    expect(dialog()).toBeNull();
    expect(container.textContent).toContain('go');
  });

  // A form that can save offers Save first: it saves, then leaves.
  it('saves and leaves where saving is possible', async () => {
    const onSave = vi.fn(() => Promise.resolve());
    await render(true, { onSave, name: 'Operations' });
    await act(async () => link().click());
    expect(dialog()!.textContent).toContain(
      'components.unsavedChanges.saveTitle',
    );
    expect(dialog()!.textContent).toContain(
      'components.unsavedChanges.saveDescriptionNamed',
    );
    await act(async () =>
      dialogButton('components.unsavedChanges.save').click(),
    );
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(container.textContent).toBe('tools page');
  });

  it('stays with the error when the save is refused', async () => {
    await render(true, {
      onSave: () => Promise.reject(new Error('Name taken')),
      error: (reason) => (reason as Error).message,
    });
    await act(async () => link().click());
    await act(async () =>
      dialogButton('components.unsavedChanges.save').click(),
    );
    expect(dialog()!.textContent).toContain('Name taken');
    expect(container.textContent).toContain('go');
  });

  // The reader goes Back while the save runs: once it lands, the page they
  // are on stays.
  describe('a save that lands after the reader went elsewhere', () => {
    function Back() {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate(-1)}>
          back
        </button>
      );
    }
    function Where() {
      return <output>{useLocation().pathname}</output>;
    }

    const holdSave = () => {
      let finish!: () => void;
      const onSave = vi.fn(
        () =>
          new Promise<void>((resolve) => {
            finish = resolve;
          }),
      );
      return { onSave, finish: () => finish() };
    };

    const saveThenGoBack = async () => {
      await act(async () => link().click());
      await act(async () =>
        dialogButton('components.unsavedChanges.save').click(),
      );
      await act(async () =>
        Array.from(container.querySelectorAll('button'))
          .find((b) => b.textContent === 'back')!
          .click(),
      );
    };
    const where = () => container.querySelector('output')!.textContent;

    it('does nothing once the builder has closed', async () => {
      const save = holdSave();
      await act(async () =>
        root.render(
          <MemoryRouter initialEntries={['/home', '/agents/new']}>
            <Back />
            <Where />
            <Routes>
              <Route path="/home" element={<p>home page</p>} />
              <Route
                path="/agents/new"
                element={<Builder dirty save={{ onSave: save.onSave }} />}
              />
              <Route path="/settings/tools" element={<p>tools page</p>} />
            </Routes>
          </MemoryRouter>,
        ),
      );
      await saveThenGoBack();
      expect(where()).toBe('/home');
      await act(async () => save.finish());
      expect(save.onSave).toHaveBeenCalledTimes(1);
      expect(where()).toBe('/home');
      expect(container.textContent).toContain('home page');
    });

    // The page that holds the guard stays open across its own tabs.
    it('only closes the dialog while the builder stays open on another page', async () => {
      const save = holdSave();
      await act(async () =>
        root.render(
          <MemoryRouter
            initialEntries={['/agents/members', '/agents/settings']}
          >
            <Back />
            <Where />
            <Routes>
              <Route
                path="/agents/:tab"
                element={<Builder dirty save={{ onSave: save.onSave }} />}
              />
              <Route path="/settings/tools" element={<p>tools page</p>} />
            </Routes>
          </MemoryRouter>,
        ),
      );
      await saveThenGoBack();
      expect(where()).toBe('/agents/members');
      await act(async () => save.finish());
      expect(where()).toBe('/agents/members');
      expect(dialog()).toBeNull();
    });
  });

  it("leaves without saving on Don't save", async () => {
    const onSave = vi.fn(() => Promise.resolve());
    await render(true, { onSave });
    await act(async () => link().click());
    await act(async () =>
      dialogButton('components.unsavedChanges.dontSave').click(),
    );
    expect(onSave).not.toHaveBeenCalled();
    expect(container.textContent).toBe('tools page');
  });

  // A new tab leaves the builder where it is, so there is nothing to lose.
  it.each([
    ['Cmd', { metaKey: true }],
    ['Ctrl', { ctrlKey: true }],
    ['Shift', { shiftKey: true }],
    ['middle', { button: 1 }],
  ])('lets a %s click open its new tab without asking', async (_, init) => {
    await render(true);
    const click = new MouseEvent('click', {
      bubbles: true,
      cancelable: true,
      ...init,
    });
    let prevented: boolean | null = null;
    const watch = (event: Event) => {
      prevented = event.defaultPrevented;
    };
    // Read after React's handler, which runs at the root.
    document.addEventListener('click', watch);
    await act(async () => link().dispatchEvent(click));
    document.removeEventListener('click', watch);
    expect(dialog()).toBeNull();
    expect(container.textContent).toContain('go');
    // React Router's Link prevents a plain click itself; for a modified one
    // the browser opens the tab, so nothing may prevent it.
    expect(prevented).toBe(false);
  });

  // "Try in chat" clears the chat's selection: only if the reader leaves.
  it('runs beforeLeave only once leaving is allowed', async () => {
    beforeLeave.mockClear();
    const chat = () =>
      Array.from(container.querySelectorAll('button')).find(
        (b) => b.textContent === 'chat',
      )!;
    await render(true);
    await act(async () => chat().click());
    expect(beforeLeave).not.toHaveBeenCalled();
    await act(async () => dialogButton('cancel').click());
    expect(beforeLeave).not.toHaveBeenCalled();
    await act(async () => chat().click());
    await act(async () =>
      dialogButton('components.unsavedChanges.leave').click(),
    );
    expect(beforeLeave).toHaveBeenCalledTimes(1);
    expect(container.textContent).toBe('connectors page');
  });

  it('runs beforeLeave at once when nothing is unsaved', async () => {
    beforeLeave.mockClear();
    await render(false);
    await act(async () =>
      Array.from(container.querySelectorAll('button'))
        .find((b) => b.textContent === 'chat')!
        .click(),
    );
    expect(beforeLeave).toHaveBeenCalledTimes(1);
    expect(container.textContent).toBe('connectors page');
  });

  it('guards a programmatic exit too', async () => {
    await render(true);
    await act(async () =>
      Array.from(container.querySelectorAll('button'))
        .find((b) => b.textContent === 'browse')!
        .click(),
    );
    await act(async () =>
      dialogButton('components.unsavedChanges.leave').click(),
    );
    expect(container.textContent).toBe('connectors page');
  });
  // A reload, a closed tab or a typed URL leaves too: the browser's own
  // prompt asks while something is unsaved, and only then.
  const unload = () => {
    const event = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  };

  it('asks the browser to confirm an unload while something is unsaved', async () => {
    await render(true);
    expect(unload()).toBe(true);
  });

  it('lets an unload go when nothing is unsaved', async () => {
    await render(false);
    expect(unload()).toBe(false);
  });

  it('stops asking on unload once the work is saved', async () => {
    await render(true);
    expect(unload()).toBe(true);
    await render(false);
    expect(unload()).toBe(false);
  });

  it('stops asking on unload once the builder unmounts', async () => {
    await render(true);
    await act(async () => root.unmount());
    expect(unload()).toBe(false);
    root = createRoot(container);
  });
});
