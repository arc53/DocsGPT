import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const mocks = vi.hoisted(() => ({
  shareAgent: vi.fn(),
  getAgentWebhook: vi.fn(),
  readAgentWebhook: vi.fn(),
  regenerateAgentKey: vi.fn(),
  regenerateAgentWebhook: vi.fn(),
  turnOffAgentWebhook: vi.fn(),
  getAgent: vi.fn(),
}));

vi.mock('react-redux', () => ({
  useDispatch: () => vi.fn(),
  useSelector: (selector: (s: unknown) => unknown) =>
    selector({ preference: { token: null } }),
}));

vi.mock('../api/services/userService', () => ({ default: mocks }));
// Tested on its own; it needs the store and the tool list. Here it only has
// to show up (or not).
vi.mock('../agents/ApiWriteAllowlist', () => ({
  default: ({ defaultOpen }: { defaultOpen?: boolean }) => (
    <div data-testid="api-write-allowlist" data-open={String(!!defaultOpen)} />
  ),
}));

// A light stand-in for the promise-aware confirm: a resolved submit closes
// it, a rejected one keeps it open with `error`.
vi.mock('./ConfirmationModal', async () => {
  const { useState } = await import('react');
  return {
    default: function MockConfirm({
      message,
      submitLabel,
      modalState,
      setModalState,
      handleSubmit,
      error,
    }: {
      message: string;
      submitLabel?: string;
      modalState: string;
      setModalState: (s: string) => void;
      handleSubmit: () => unknown;
      error?: string;
    }) {
      const [failed, setFailed] = useState(false);
      if (modalState !== 'ACTIVE') return null;
      const submit = () => {
        const result = handleSubmit();
        if (result instanceof Promise) {
          result.then(
            () => setModalState('INACTIVE'),
            () => setFailed(true),
          );
        } else setModalState('INACTIVE');
      };
      return (
        <div
          data-testid="confirm"
          data-message={message}
          data-submit={submitLabel}
        >
          {failed && <p data-testid="confirm-error">{error}</p>}
          <button type="button" data-testid="confirm-key" onClick={submit} />
        </div>
      );
    },
  };
});

import type { Agent } from '../agents/types';
import AgentDetailsModal from './AgentDetailsModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const respond = (body: unknown, ok = true) =>
  Promise.resolve({ ok, json: () => Promise.resolve(body) });

describe('AgentDetailsModal', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    Object.values(mocks).forEach((m) => m.mockReset());
    document.body.innerHTML = '';
  });

  const render = async (agent: Partial<Agent>, openApiWrites?: boolean) => {
    await act(async () => {
      root.render(
        <AgentDetailsModal
          agent={{ id: 'a1', name: 'Bot', ...agent } as Agent}
          mode="edit"
          modalState="ACTIVE"
          setModalState={() => undefined}
          openApiWrites={openApiWrites}
        />,
      );
    });
  };

  // The three sections each have a Generate button until they hold a value.
  const generateButtons = () =>
    Array.from(document.querySelectorAll('button')).filter(
      (b) => b.textContent === 'modals.agentDetails.generate',
    );

  it('generates a missing API key through the reset confirmation', async () => {
    mocks.regenerateAgentKey.mockReturnValue(respond({ key: 'new-key' }));
    await render({ status: 'published' });
    const [, apiKey] = generateButtons();
    await act(async () => apiKey.click());
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-testid="confirm-key"]')!
        .click(),
    );
    expect(mocks.regenerateAgentKey).toHaveBeenCalledWith('a1', null);
    expect(document.body.textContent).toContain('new-key');
  });

  it('asks a draft to publish first instead of offering a key', async () => {
    await render({ status: 'draft' });
    expect(generateButtons()).toHaveLength(2);
    expect(document.body.textContent).toContain(
      'modals.agentDetails.apiKeyAfterPublish',
    );
  });

  // The allowlist acts on the owner's connected accounts; the server keeps
  // it unchanged for anyone else, so only the owner sees it.
  describe('API write allowlist', () => {
    const allowlist = () =>
      document.querySelector('[data-testid="api-write-allowlist"]');

    it('shows it to the owner of an agent with a key', async () => {
      await render({ status: 'published', key: 'k-1', access: 'owner' });
      expect(allowlist()).not.toBeNull();
    });

    // It covers the widget and the public link too, not just the key, so
    // it is the modal's last group rather than part of API key.
    it('is its own last group, after the webhook', async () => {
      await render({ status: 'published', key: 'k-1', access: 'owner' });
      const headings = Array.from(document.querySelectorAll('h3'));
      const apiKey = headings.find(
        (h) => h.textContent === 'modals.agentDetails.apiKey',
      )!;
      const webhook = headings.find(
        (h) => h.textContent === 'modals.agentDetails.webhookUrl',
      )!;
      const list = allowlist()!;
      expect(apiKey.closest('div.flex-col')!.contains(list)).toBe(false);
      expect(
        webhook.compareDocumentPosition(list) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(list.parentElement!.lastElementChild).toBe(list);
    });

    it('starts it folded, or open when sent to allow changes', async () => {
      await render({ status: 'published', key: 'k-1', access: 'owner' });
      expect(allowlist()?.getAttribute('data-open')).toBe('false');
      await render({ status: 'published', key: 'k-1', access: 'owner' }, true);
      expect(allowlist()?.getAttribute('data-open')).toBe('true');
    });

    it('hides it from an editor, even with a key', async () => {
      await render({
        status: 'published',
        key: 'k-1',
        access: 'editor',
        allowed_actions: ['view', 'edit', 'manage_access_details'],
      });
      expect(allowlist()).toBeNull();
    });

    it('hides it until the agent has a key', async () => {
      await render({ status: 'published', access: 'owner' });
      expect(allowlist()).toBeNull();
    });
  });

  it('shows a refused public link in an alert', async () => {
    mocks.shareAgent.mockReturnValue(
      respond({ success: false, message: 'Not allowed' }, false),
    );
    await render({ status: 'published' });
    await act(async () => generateButtons()[0].click());
    const alert = document.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('Not allowed');
    // Destructive Alerts lead with CircleAlert, like every other one.
    expect(alert?.querySelector('svg.lucide-circle-alert')).not.toBeNull();
    expect(alert?.querySelector('svg.lucide-circle-x')).toBeNull();
  });

  it("says which tools on a team's account keep the agent inside the team", async () => {
    const refusal = {
      success: false,
      error: 'team_connection_outside',
      code: 'team_connection_outside',
      message: 'server words',
      tools: [{ id: 'tl1', name: 'Create issue', connector_name: 'GitHub' }],
    };
    mocks.shareAgent.mockReturnValue(respond(refusal, false));
    mocks.getAgentWebhook.mockReturnValue(respond(refusal, false));
    await render({ status: 'published' });
    const [publicLink] = generateButtons();
    await act(async () => publicLink.click());
    let alert = document.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain(
      'settings.connectors.team.errors.teamConnectionOutsideNamed',
    );
    expect(alert?.textContent).not.toContain('server words');
    const buttons = generateButtons();
    await act(async () => buttons[buttons.length - 1].click());
    alert = document.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain(
      'settings.connectors.team.errors.teamConnectionOutsideNamed',
    );
  });

  it('words a refused key reset over a team account in the confirm', async () => {
    mocks.regenerateAgentKey.mockReturnValue(
      respond(
        {
          success: false,
          error: 'team_connection_outside',
          code: 'team_connection_outside',
          message: 'server words',
          tools: [{ id: 'tl1', name: 'Create issue' }],
        },
        false,
      ),
    );
    await render({ status: 'published' });
    const [, apiKey] = generateButtons();
    await act(async () => apiKey.click());
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-testid="confirm-key"]')!
        .click(),
    );
    expect(
      document.querySelector('[data-testid="confirm-error"]')?.textContent,
    ).toBe('settings.connectors.team.errors.teamConnectionOutsideNamed');
  });

  it('shows a failed webhook in an alert with a fallback message', async () => {
    mocks.getAgentWebhook.mockReturnValue(respond({}, false));
    await render({ status: 'published' });
    const buttons = generateButtons();
    await act(async () => buttons[buttons.length - 1].click());
    const alert = document.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('modals.agentDetails.actionFailed');
  });

  const resetKey = async () => {
    await render({ status: 'published' });
    const [, apiKey] = generateButtons();
    await act(async () => apiKey.click());
    await act(async () =>
      document
        .querySelector<HTMLButtonElement>('[data-testid="confirm-key"]')!
        .click(),
    );
  };

  it('keeps a refused key reset in the confirm with the server message', async () => {
    mocks.regenerateAgentKey.mockReturnValue(
      respond({ success: false, message: 'Key locked' }, false),
    );
    await resetKey();
    expect(document.querySelector('[data-testid="confirm"]')).not.toBeNull();
    expect(
      document.querySelector('[data-testid="confirm-error"]')?.textContent,
    ).toBe('Key locked');
    // Said once, in the dialog: no Alert in the modal underneath.
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });

  it('falls back to actionFailed when the reset request throws', async () => {
    mocks.regenerateAgentKey.mockImplementation(() =>
      Promise.reject(new Error('x')),
    );
    await resetKey();
    expect(
      document.querySelector('[data-testid="confirm-error"]')?.textContent,
    ).toBe('modals.agentDetails.actionFailed');
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });

  it('closes the confirm once the key is reset', async () => {
    mocks.regenerateAgentKey.mockReturnValue(respond({ key: 'new-key' }));
    await resetKey();
    expect(document.querySelector('[data-testid="confirm"]')).toBeNull();
  });
  // A webhook that is on: its URL, Reset URL, and Turn off in a ⋯ beside it.
  describe('webhook URL', () => {
    const URL1 = 'http://api.test/api/webhooks/agents/tok-1';
    const URL2 = 'http://api.test/api/webhooks/agents/tok-2';
    const outside = (webhook: boolean) => ({
      api_key: true,
      public_link: false,
      webhook,
      paid_by: null,
      paused_for: null,
      can_take_over: false,
    });
    const renderOn = async () => {
      mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
      mocks.getAgent.mockReturnValue(respond({}));
      await render({
        status: 'published',
        key: 'abcd...wxyz',
        outside_access: outside(true),
      });
    };
    const buttonNamed = (name: string) =>
      Array.from(document.querySelectorAll('button')).find(
        (b) => b.textContent === name,
      );
    const confirmDialog = () =>
      document.querySelector<HTMLElement>('[data-testid="confirm"]');
    const submit = () =>
      act(async () =>
        document
          .querySelector<HTMLButtonElement>('[data-testid="confirm-key"]')!
          .click(),
      );
    const openMenu = async () => {
      const trigger = document.querySelector<HTMLButtonElement>(
        '[aria-label="modals.agentDetails.webhookActions"]',
      )!;
      await act(async () => {
        trigger.dispatchEvent(
          new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
        );
      });
      return trigger;
    };
    const turnOffItem = () =>
      Array.from(document.querySelectorAll('[role="menuitem"]')).find(
        (item) => item.textContent === 'modals.agentDetails.turnOffWebhook',
      ) as HTMLElement | undefined;

    it('reads the URL on open when the webhook is on', async () => {
      await renderOn();
      // The read that never makes a URL, not Generate's.
      expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(1);
      expect(mocks.readAgentWebhook).toHaveBeenCalledWith('a1', null);
      expect(mocks.getAgentWebhook).not.toHaveBeenCalled();
      expect(document.body.textContent).toContain(URL1);
      expect(buttonNamed('modals.agentDetails.generate')).toBeDefined();
      // Generate is the public link's; the webhook has Reset URL and its ⋯.
      expect(generateButtons()).toHaveLength(1);
      expect(buttonNamed('modals.agentDetails.resetUrl')).toBeDefined();
    });

    it('reads nothing when the webhook is off', async () => {
      await render({ status: 'published', outside_access: outside(false) });
      expect(mocks.readAgentWebhook).not.toHaveBeenCalled();
      expect(mocks.getAgentWebhook).not.toHaveBeenCalled();
      expect(buttonNamed('modals.agentDetails.resetUrl')).toBeUndefined();
    });

    it('resets the URL after its confirm', async () => {
      await renderOn();
      mocks.regenerateAgentWebhook.mockReturnValue(
        respond({ webhook_url: URL2 }),
      );
      await act(async () =>
        buttonNamed('modals.agentDetails.resetUrl')!.click(),
      );
      expect(mocks.regenerateAgentWebhook).not.toHaveBeenCalled();
      expect(confirmDialog()?.dataset.message).toBe(
        'modals.agentDetails.resetWebhookConfirm',
      );
      expect(confirmDialog()?.dataset.submit).toBe('modals.agentDetails.reset');
      await submit();
      expect(mocks.regenerateAgentWebhook).toHaveBeenCalledWith('a1', null);
      expect(document.body.textContent).toContain(URL2);
      expect(document.body.textContent).not.toContain(URL1);
      expect(confirmDialog()).toBeNull();
    });

    it('keeps a refused reset in its confirm, with the old URL', async () => {
      await renderOn();
      mocks.regenerateAgentWebhook.mockReturnValue(
        respond({ success: false, message: 'Not allowed' }, false),
      );
      await act(async () =>
        buttonNamed('modals.agentDetails.resetUrl')!.click(),
      );
      await submit();
      expect(
        document.querySelector('[data-testid="confirm-error"]')?.textContent,
      ).toBe('Not allowed');
      expect(document.body.textContent).toContain(URL1);
      expect(document.querySelector('[role="alert"]')).toBeNull();
    });

    it('turns the webhook off from its menu after a confirm', async () => {
      await renderOn();
      mocks.turnOffAgentWebhook.mockReturnValue(respond({ success: true }));
      await openMenu();
      const item = turnOffItem();
      expect(item).toBeDefined();
      expect(item!.getAttribute('data-variant')).toBe('destructive');
      await act(async () => item!.click());
      expect(mocks.turnOffAgentWebhook).not.toHaveBeenCalled();
      expect(confirmDialog()?.dataset.message).toBe(
        'modals.agentDetails.turnOffWebhookConfirm',
      );
      expect(confirmDialog()?.dataset.submit).toBe(
        'modals.agentDetails.turnOff',
      );
      await submit();
      expect(mocks.turnOffAgentWebhook).toHaveBeenCalledWith('a1', null);
      expect(document.body.textContent).not.toContain(URL1);
      // Back to its off state: Generate, and "Not generated".
      expect(generateButtons()).toHaveLength(2);
      expect(document.body.textContent).toContain(
        'modals.agentDetails.notGenerated',
      );
      expect(buttonNamed('modals.agentDetails.resetUrl')).toBeUndefined();
    });

    it('keeps a refused turn off in its confirm, with the URL', async () => {
      await renderOn();
      mocks.turnOffAgentWebhook.mockReturnValue(
        respond({ success: false, message: 'Nope' }, false),
      );
      await openMenu();
      await act(async () => turnOffItem()!.click());
      await submit();
      expect(
        document.querySelector('[data-testid="confirm-error"]')?.textContent,
      ).toBe('Nope');
      expect(document.body.textContent).toContain(URL1);
    });

    // The agent it was opened with still says `webhook: true` once it is
    // off (the page keeps its copy); the read then finds no URL and makes none.
    it('shows a webhook that is off by now as off, and turns nothing on', async () => {
      mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: null }));
      await render({
        status: 'published',
        key: 'abcd...wxyz',
        outside_access: outside(true),
      });
      expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(1);
      expect(mocks.getAgentWebhook).not.toHaveBeenCalled();
      expect(document.body.textContent).toContain(
        'modals.agentDetails.notGenerated',
      );
      expect(generateButtons()).toHaveLength(2);
    });

    // The modal stays mounted between openings; a URL from an earlier one
    // may have been reset or turned off elsewhere since.
    it('reads the URL again on each opening', async () => {
      const agent = {
        id: 'a1',
        name: 'Bot',
        status: 'published',
        key: 'abcd...wxyz',
        outside_access: outside(true),
      } as Agent;
      const renderIn = (modalState: 'ACTIVE' | 'INACTIVE') =>
        act(async () => {
          root.render(
            <AgentDetailsModal
              agent={agent}
              mode="edit"
              modalState={modalState}
              setModalState={() => undefined}
            />,
          );
        });
      mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
      await renderIn('ACTIVE');
      expect(document.body.textContent).toContain(URL1);
      await renderIn('INACTIVE');
      mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: null }));
      await renderIn('ACTIVE');
      expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(2);
      expect(document.body.textContent).not.toContain(URL1);
      expect(generateButtons()).toHaveLength(2);
    });

    // A webhook made in the modal is on: the next opening reads its URL,
    // whether or not the read of who pays came back, and through a page
    // that hands down a new copy of the same agent.
    describe('after Generate', () => {
      const offAgent = () =>
        ({
          id: 'a1',
          name: 'Bot',
          status: 'published',
          key: 'abcd...wxyz',
          outside_access: outside(false),
        }) as Agent;
      const renderWith = (agent: Agent, modalState: 'ACTIVE' | 'INACTIVE') =>
        act(async () => {
          root.render(
            <AgentDetailsModal
              agent={agent}
              mode="edit"
              modalState={modalState}
              setModalState={() => undefined}
            />,
          );
        });
      const generate = () => act(async () => generateButtons().at(-1)!.click());

      // The form opens details immediately after Publish, before it has
      // outside_access. The payer response is independent of the URL read.
      const published = (id = 'a1'): Agent => ({
        ...offAgent(),
        id,
        outside_access: undefined,
        workspace: { kind: 'team', team_id: 't1' },
      });
      const paid = {
        ...outside(true),
        paid_by: { user_id: 'u1', label: 'Admin' },
      };

      it.each([
        ['success', { outside_access: paid }, true],
        ['failure', {}, false],
        ['missing', {}, true],
        ['stale', { outside_access: outside(false) }, true],
      ] as const)(
        "restores a new agent's controls after payer refresh (%s)",
        async (result, body, ok) => {
          const agent = published();
          mocks.getAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
          mocks.getAgent.mockReturnValue(respond(body, ok));
          await renderWith(agent, 'ACTIVE');
          await generate();
          expect(document.body.textContent).toContain(URL1);
          expect(mocks.readAgentWebhook).not.toHaveBeenCalled();
          expect(mocks.getAgent).toHaveBeenCalledWith('a1', null);
          if (result === 'success')
            expect(document.body.textContent).toContain('payer.common.paidBy');

          await renderWith(agent, 'INACTIVE');
          mocks.readAgentWebhook.mockReturnValue(
            respond({ webhook_url: URL2 }),
          );
          await renderWith({ ...agent }, 'ACTIVE');
          expect(mocks.getAgentWebhook).toHaveBeenCalledTimes(1);
          expect(mocks.readAgentWebhook).toHaveBeenCalledWith('a1', null);
          expect(document.querySelector(`a[href="${URL2}"]`)).not.toBeNull();
          expect(buttonNamed('modals.agentDetails.resetUrl')).toBeDefined();
          await openMenu();
          expect(turnOffItem()).toBeDefined();
        },
      );

      it.each(['closed', 'reopened'])(
        "reads a new agent's current URL when Generate finishes while %s",
        async (state) => {
          const agent = published();
          const pending = Promise.withResolvers<unknown>();
          mocks.getAgentWebhook.mockReturnValue(pending.promise);
          mocks.getAgent.mockRejectedValue(new Error('offline'));
          mocks.readAgentWebhook.mockReturnValue(
            respond({ webhook_url: URL2 }),
          );
          await renderWith(agent, 'ACTIVE');
          await generate();
          await renderWith(agent, 'INACTIVE');
          if (state === 'reopened') await renderWith(agent, 'ACTIVE');
          expect(mocks.readAgentWebhook).not.toHaveBeenCalled();
          await act(async () =>
            pending.resolve(respond({ webhook_url: URL1 })),
          );
          if (state === 'closed') await renderWith(agent, 'ACTIVE');
          expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(1);
          expect(document.body.textContent).toContain(URL2);
          expect(document.body.textContent).not.toContain(URL1);
        },
      );

      it.each([
        ['turn off', false],
        ['empty read', false],
        ['empty read', true],
      ] as const)(
        'forgets a generated webhook after %s even if the payer response arrives late (API key: %s)',
        async (action, apiKey) => {
          const agent = {
            ...published(),
            key: apiKey ? 'abcd...wxyz' : undefined,
          };
          const payer = Promise.withResolvers<unknown>();
          mocks.getAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
          mocks.getAgent
            .mockReturnValueOnce(payer.promise)
            .mockReturnValue(respond({}, false));
          mocks.readAgentWebhook.mockReturnValue(
            respond({ webhook_url: null }),
          );
          await renderWith(agent, 'ACTIVE');
          await generate();
          if (action === 'turn off') {
            mocks.turnOffAgentWebhook.mockReturnValue(
              respond({ success: true }),
            );
            await openMenu();
            await act(async () => turnOffItem()!.click());
            await submit();
          } else {
            await renderWith(agent, 'INACTIVE');
            await renderWith(agent, 'ACTIVE');
          }
          await act(async () =>
            payer.resolve(
              respond({ outside_access: { ...paid, api_key: apiKey } }),
            ),
          );
          await renderWith(agent, 'INACTIVE');
          await renderWith(agent, 'ACTIVE');
          expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(
            action === 'empty read' ? 1 : 0,
          );
          // The other way in still has a payer even after the URL is gone.
          expect(
            document.body.textContent?.includes('payer.common.paidBy'),
          ).toBe(apiKey);
          expect(buttonNamed('modals.agentDetails.resetUrl')).toBeUndefined();
          expect(generateButtons()).toHaveLength(apiKey ? 2 : 3);
          expect(document.body.textContent).toContain(
            'modals.agentDetails.notGenerated',
          );
        },
      );

      it('retries a failed URL read on the next opening without generating again', async () => {
        const agent = published();
        mocks.getAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
        mocks.getAgent.mockReturnValue(respond({}, false));
        mocks.readAgentWebhook
          .mockReturnValueOnce(respond({}, false))
          .mockReturnValueOnce(respond({ webhook_url: URL2 }));
        await renderWith(agent, 'ACTIVE');
        await generate();
        await renderWith(agent, 'INACTIVE');
        await renderWith(agent, 'ACTIVE');
        expect(document.querySelector('[role="alert"]')).not.toBeNull();
        await renderWith(agent, 'INACTIVE');
        await renderWith(agent, 'ACTIVE');
        expect(mocks.getAgentWebhook).toHaveBeenCalledTimes(1);
        expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(2);
        expect(document.querySelector('[role="alert"]')).toBeNull();
        expect(document.body.textContent).toContain(URL2);
      });

      it.each(['generating', 'generated', 'reading'])(
        'keeps the URL and pending calls with the original agent when switching while %s',
        async (stage) => {
          const agent = published();
          const pending = Promise.withResolvers<unknown>();
          const payer = Promise.withResolvers<unknown>();
          mocks.getAgentWebhook.mockReturnValue(
            stage === 'generating'
              ? pending.promise
              : respond({ webhook_url: URL1 }),
          );
          mocks.getAgent.mockReturnValue(payer.promise);
          mocks.readAgentWebhook.mockReturnValue(pending.promise);
          await renderWith(agent, 'ACTIVE');
          await generate();
          if (stage === 'reading') {
            await renderWith(agent, 'INACTIVE');
            await renderWith(agent, 'ACTIVE');
            expect(mocks.readAgentWebhook).toHaveBeenCalledWith('a1', null);
          }
          await renderWith(published('a2'), 'ACTIVE');
          expect(generateButtons().at(-1)!.disabled).toBe(false);
          await act(async () =>
            pending.resolve(respond({ webhook_url: URL1 })),
          );
          await act(async () =>
            payer.resolve(respond({ outside_access: paid })),
          );
          expect(document.body.textContent).not.toContain(URL1);
          expect(document.body.textContent).not.toContain(
            'payer.common.paidBy',
          );
          expect(mocks.readAgentWebhook).not.toHaveBeenCalledWith('a2', null);
          if (stage === 'generating')
            expect(mocks.getAgent).not.toHaveBeenCalled();
          expect(generateButtons()).toHaveLength(2);
        },
      );

      it('accepts a fresh on flag after an empty read cleared the generated URL', async () => {
        const agent = published();
        mocks.getAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
        mocks.getAgent.mockReturnValue(respond({}, false));
        mocks.readAgentWebhook
          .mockReturnValueOnce(respond({ webhook_url: null }))
          .mockReturnValueOnce(respond({ webhook_url: URL2 }));
        await renderWith(agent, 'ACTIVE');
        await generate();
        await renderWith(agent, 'INACTIVE');
        await renderWith(agent, 'ACTIVE');
        expect(buttonNamed('modals.agentDetails.resetUrl')).toBeUndefined();
        await renderWith({ ...agent, outside_access: outside(true) }, 'ACTIVE');
        expect(document.body.textContent).toContain(URL2);
        expect(mocks.getAgentWebhook).toHaveBeenCalledTimes(1);
      });

      it.each(['reset', 'turn off'])(
        'waits for a pending %s before reading the URL on reopen',
        async (action) => {
          const agent = offAgent();
          const write = Promise.withResolvers<unknown>();
          mocks.getAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
          mocks.getAgent.mockReturnValue(respond({}, false));
          mocks.regenerateAgentWebhook.mockReturnValue(write.promise);
          mocks.turnOffAgentWebhook.mockReturnValue(write.promise);
          mocks.readAgentWebhook.mockReturnValue(
            respond({ webhook_url: URL2 }),
          );
          await renderWith(agent, 'ACTIVE');
          await generate();
          if (action === 'reset') {
            await act(async () =>
              buttonNamed('modals.agentDetails.resetUrl')!.click(),
            );
          } else {
            await openMenu();
            await act(async () => turnOffItem()!.click());
          }
          await submit();
          await renderWith(agent, 'INACTIVE');
          await renderWith(agent, 'ACTIVE');
          expect(mocks.readAgentWebhook).not.toHaveBeenCalled();
          await act(async () =>
            write.resolve(
              respond(
                action === 'reset' ? { webhook_url: URL1 } : { success: true },
              ),
            ),
          );
          expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(
            action === 'reset' ? 1 : 0,
          );
          const link = document.querySelector(`a[href="${URL2}"]`);
          if (action === 'reset') {
            expect(link?.textContent).toBe(URL2);
          } else {
            expect(link).toBeNull();
            expect(document.body.textContent).not.toContain(URL2);
          }
          expect(document.body.textContent).not.toContain(URL1);
        },
      );

      it('reads the URL on the next opening when the payer read fails', async () => {
        const agent = offAgent();
        mocks.getAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
        mocks.getAgent.mockReturnValue(respond({}, false));
        await renderWith(agent, 'ACTIVE');
        await generate();
        expect(document.body.textContent).toContain(URL1);
        await renderWith(agent, 'INACTIVE');
        mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
        await renderWith(agent, 'ACTIVE');
        expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(1);
        expect(document.body.textContent).toContain(URL1);
      });

      // The URL may be reset elsewhere between the openings: a Generate that
      // lands after closing doesn't stand in for the next opening's read.
      it('reads the URL on the next opening when Generate lands after closing', async () => {
        const agent = offAgent();
        let land: (url: string) => void = () => undefined;
        mocks.getAgentWebhook.mockImplementation(
          () =>
            new Promise((resolve) => {
              land = (url) =>
                resolve({
                  ok: true,
                  json: () => Promise.resolve({ webhook_url: url }),
                });
            }),
        );
        mocks.getAgent.mockReturnValue(respond({}));
        await renderWith(agent, 'ACTIVE');
        await generate();
        await renderWith(agent, 'INACTIVE');
        await act(async () => land(URL1));
        mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: URL2 }));
        await renderWith(agent, 'ACTIVE');
        expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(1);
        expect(document.body.textContent).toContain(URL2);
        expect(document.body.textContent).not.toContain(URL1);
      });

      it('reads the URL when Generate lands in the next opening', async () => {
        const agent = offAgent();
        let land: (url: string) => void = () => undefined;
        mocks.getAgentWebhook.mockImplementation(
          () =>
            new Promise((resolve) => {
              land = (url) =>
                resolve({
                  ok: true,
                  json: () => Promise.resolve({ webhook_url: url }),
                });
            }),
        );
        mocks.getAgent.mockReturnValue(respond({}));
        await renderWith(agent, 'ACTIVE');
        await generate();
        await renderWith(agent, 'INACTIVE');
        await renderWith(agent, 'ACTIVE');
        expect(mocks.readAgentWebhook).not.toHaveBeenCalled();
        mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: URL2 }));
        await act(async () => land(URL1));
        expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(1);
        expect(document.body.textContent).toContain(URL2);
        expect(document.body.textContent).not.toContain(URL1);
      });

      it('reads the URL on the next opening after a new copy of the agent', async () => {
        const agent = offAgent();
        mocks.getAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
        mocks.getAgent.mockReturnValue(
          respond({ outside_access: outside(true) }),
        );
        await renderWith(agent, 'ACTIVE');
        await generate();
        await renderWith(agent, 'INACTIVE');
        // A form edit: the page's agent is a new object, its access the same.
        await renderWith({ ...agent, name: 'Bot 2' }, 'INACTIVE');
        mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
        await renderWith({ ...agent, name: 'Bot 2' }, 'ACTIVE');
        expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(1);
        expect(document.body.textContent).toContain(URL1);
      });
    });

    // The page may close the modal while a reset is out; the URL it brings
    // back may be reset again elsewhere before the next opening.
    it('reads the URL on the next opening when a reset lands after closing', async () => {
      const URL3 = 'http://api.test/api/webhooks/agents/tok-3';
      const agent = {
        id: 'a1',
        name: 'Bot',
        status: 'published',
        key: 'abcd...wxyz',
        outside_access: outside(true),
      } as Agent;
      const renderIn = (modalState: 'ACTIVE' | 'INACTIVE') =>
        act(async () => {
          root.render(
            <AgentDetailsModal
              agent={agent}
              mode="edit"
              modalState={modalState}
              setModalState={() => undefined}
            />,
          );
        });
      let land: (url: string) => void = () => undefined;
      mocks.regenerateAgentWebhook.mockImplementation(
        () =>
          new Promise((resolve) => {
            land = (url) =>
              resolve({
                ok: true,
                json: () => Promise.resolve({ webhook_url: url }),
              });
          }),
      );
      mocks.getAgent.mockReturnValue(respond({}));
      mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: URL1 }));
      await renderIn('ACTIVE');
      await act(async () =>
        buttonNamed('modals.agentDetails.resetUrl')!.click(),
      );
      await submit();
      await renderIn('INACTIVE');
      await act(async () => land(URL2));
      mocks.readAgentWebhook.mockReturnValue(respond({ webhook_url: URL3 }));
      await renderIn('ACTIVE');
      expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(2);
      expect(document.body.textContent).toContain(URL3);
      expect(document.body.textContent).not.toContain(URL2);
    });

    it("drops an earlier opening's read that lands after a turn off", async () => {
      const agent = {
        id: 'a1',
        name: 'Bot',
        status: 'published',
        key: 'abcd...wxyz',
        outside_access: outside(true),
      } as Agent;
      const renderIn = (modalState: 'ACTIVE' | 'INACTIVE') =>
        act(async () => {
          root.render(
            <AgentDetailsModal
              agent={agent}
              mode="edit"
              modalState={modalState}
              setModalState={() => undefined}
            />,
          );
        });
      const reads: ((url: string) => void)[] = [];
      mocks.readAgentWebhook.mockImplementation(
        () =>
          new Promise((resolve) =>
            reads.push((url) =>
              resolve({
                ok: true,
                json: () => Promise.resolve({ webhook_url: url }),
              }),
            ),
          ),
      );
      mocks.getAgent.mockReturnValue(respond({}));
      mocks.turnOffAgentWebhook.mockReturnValue(respond({ success: true }));
      await renderIn('ACTIVE');
      await renderIn('INACTIVE');
      await renderIn('ACTIVE');
      expect(reads).toHaveLength(2);
      await act(async () => reads[1](URL2));
      expect(document.body.textContent).toContain(URL2);
      await openMenu();
      await act(async () => turnOffItem()!.click());
      await submit();
      expect(document.body.textContent).not.toContain(URL2);
      await act(async () => reads[0](URL1));
      expect(document.body.textContent).not.toContain(URL1);
      expect(generateButtons()).toHaveLength(2);
    });

    // An earlier opening's read landing doesn't end this opening's wait:
    // Generate stays busy until this opening's read is back.
    it("keeps the webhook busy while this opening's read is out", async () => {
      const agent = {
        id: 'a1',
        name: 'Bot',
        status: 'published',
        key: 'abcd...wxyz',
        outside_access: outside(true),
      } as Agent;
      const renderIn = (modalState: 'ACTIVE' | 'INACTIVE') =>
        act(async () => {
          root.render(
            <AgentDetailsModal
              agent={agent}
              mode="edit"
              modalState={modalState}
              setModalState={() => undefined}
            />,
          );
        });
      const reads: ((url: string) => void)[] = [];
      mocks.readAgentWebhook.mockImplementation(
        () =>
          new Promise((resolve) =>
            reads.push((url) =>
              resolve({
                ok: true,
                json: () => Promise.resolve({ webhook_url: url }),
              }),
            ),
          ),
      );
      await renderIn('ACTIVE');
      await renderIn('INACTIVE');
      await renderIn('ACTIVE');
      expect(reads).toHaveLength(2);
      const webhookGenerate = () => generateButtons().at(-1)!;
      expect(webhookGenerate().getAttribute('aria-busy')).toBe('true');
      await act(async () => reads[0](URL1));
      expect(webhookGenerate().getAttribute('aria-busy')).toBe('true');
      expect(webhookGenerate().disabled).toBe(true);
      await act(async () => reads[1](URL2));
      expect(document.body.textContent).toContain(URL2);
      expect(document.querySelector('button[aria-busy="true"]')).toBeNull();
    });

    // A read still out when the modal closes ends its wait when it lands,
    // so an opening that reads nothing (turned off elsewhere) isn't busy.
    it('ends the wait of a read that lands after closing', async () => {
      const agent = {
        id: 'a1',
        name: 'Bot',
        status: 'published',
        key: 'abcd...wxyz',
        outside_access: outside(true),
      } as Agent;
      const renderWith = (a: Agent, modalState: 'ACTIVE' | 'INACTIVE') =>
        act(async () => {
          root.render(
            <AgentDetailsModal
              agent={a}
              mode="edit"
              modalState={modalState}
              setModalState={() => undefined}
            />,
          );
        });
      let land: (url: string) => void = () => undefined;
      mocks.readAgentWebhook.mockImplementation(
        () =>
          new Promise((resolve) => {
            land = (url) =>
              resolve({
                ok: true,
                json: () => Promise.resolve({ webhook_url: url }),
              });
          }),
      );
      await renderWith(agent, 'ACTIVE');
      await renderWith(agent, 'INACTIVE');
      await act(async () => land(URL1));
      const off = { ...agent, outside_access: outside(false) };
      await renderWith(off, 'INACTIVE');
      await renderWith(off, 'ACTIVE');
      expect(mocks.readAgentWebhook).toHaveBeenCalledTimes(1);
      expect(generateButtons()).toHaveLength(2);
      expect(document.querySelector('button[aria-busy="true"]')).toBeNull();
    });

    it('puts the ⋯ last in the header row', async () => {
      await renderOn();
      const trigger = document.querySelector(
        '[aria-label="modals.agentDetails.webhookActions"]',
      )!;
      const row = buttonNamed('modals.agentDetails.resetUrl')!.parentElement!;
      expect(row.contains(trigger)).toBe(true);
      expect(row.lastElementChild!.contains(trigger)).toBe(true);
    });
  });
});
