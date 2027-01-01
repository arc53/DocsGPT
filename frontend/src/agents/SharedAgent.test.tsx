import { act, useContext } from 'react';
import { createRoot, type Root } from 'react-dom/client';

// Each selector reads its own value; anything unset reads null.
const redux = vi.hoisted(() => ({
  values: new Map<unknown, unknown>(),
  dispatch: vi.fn(),
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: unknown) => redux.values.get(selector) ?? null,
  useDispatch: () => redux.dispatch,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const route = vi.hoisted(() => ({ agentId: 'share-token' }));
vi.mock('react-router-dom', () => ({ useParams: () => route }));

const media = vi.hoisted(() => ({ isMobile: false, isDesktop: true }));
vi.mock('../hooks', async (original) => ({
  ...(await original<object>()),
  useMediaQuery: () => media,
}));

// The composer as the page drives it: what it was handed, and its submit.
type ComposerProps = {
  placeholder?: string;
  confirmSend?: (send: () => void) => void;
  onSubmit: (text: string) => void;
  queuedQuestion?: string | null;
  onQueuedQuestionConsumed?: () => void;
};
const composer = vi.hoisted(() => ({ props: null as unknown }));
vi.mock('../components/MessageInput', () => ({
  default: (props: unknown) => {
    composer.props = props;
    return null;
  },
}));
vi.mock('../conversation/ConversationMessages', () => ({
  default: (props: {
    isSplitView?: boolean;
    starters?: string[];
    handleQuestion: (args: { question: string }) => void;
    onQuestionAction?: (
      callId: string,
      action: { answer: string } | { skipped: true },
    ) => void;
    onToolAction?: (
      callId: string,
      decision: 'approved' | 'denied',
      comment?: string,
    ) => void;
    onOpenArtifact?: (request: OpenArtifactRequest) => void;
  }) => (
    <div data-testid="messages" data-split={String(props.isSplitView)}>
      <OpenSources />
      {/* A starter, as the empty chat's AgentStarters sends it. */}
      {props.starters?.map((starter) => (
        <button
          key={starter}
          type="button"
          data-testid="starter"
          onClick={() => props.handleQuestion({ question: starter })}
        >
          {starter}
        </button>
      ))}
      {props.onQuestionAction && (
        <button
          type="button"
          data-testid="answer-cards"
          onClick={() =>
            props.onQuestionAction?.('call-1', { answer: 'Size → Large' })
          }
        />
      )}
      {/* The approval card's Approve and Deny. */}
      {props.onToolAction && (
        <>
          <button
            type="button"
            data-testid="approve-call"
            onClick={() => props.onToolAction?.('call-2', 'approved')}
          />
          <button
            type="button"
            data-testid="deny-call"
            onClick={() =>
              props.onToolAction?.('call-2', 'denied', 'Not this vendor')
            }
          />
        </>
      )}
      {props.onOpenArtifact && (
        <button
          type="button"
          data-testid="open-artifact"
          onClick={() =>
            props.onOpenArtifact?.({
              id: 'run-file',
              toolName: '',
              version: 1,
              kind: 'document',
            })
          }
        />
      )}
    </div>
  ),
}));
vi.mock('../components/ArtifactPanel', async () => {
  const { PanelHeader } = await import('../components/ui/side-panel');
  return {
    default: (props: { artifactId: string }) => (
      <div data-testid="artifact-panel">
        <PanelHeader title={props.artifactId} />
      </div>
    ),
  };
});
vi.mock('../conversation/SourcesPanel', () => ({
  default: () => <div data-testid="sources-panel" />,
}));
vi.mock('./SharedAgentCard', () => ({ default: () => null }));
vi.mock('../conversation/conversationSlice', () => ({
  NOT_PENDING_CODE: 'tool_call_not_pending',
  addQuery: vi.fn(),
  expireToolPause: vi.fn(),
  decideToolCall: vi.fn((args: unknown) => ({ type: 'decideToolCall', args })),
  fetchAnswer: vi.fn(),
  resendQuery: vi.fn(),
  resumeQuestion: vi.fn((args: unknown) => ({ type: 'resumeQuestion', args })),
  selectQueries: () => [],
  selectStatus: () => 'idle',
}));

// The follow into the agent's workspace, as a plain action to look for.
vi.mock('../conversation/followWorkspace', () => ({
  followItemWorkspace: vi.fn((workspace: unknown) => ({
    type: 'test/follow',
    workspace,
  })),
}));

const getSharedAgent = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: {
    getSharedAgent: (...args: unknown[]) => getSharedAgent(...args),
  },
}));

import type { OpenArtifactRequest } from '../conversation/artifactCards';
import { ChatCompanionContext } from '../conversation/chatCompanion';
import SharedAgent from './SharedAgent';
import {
  addQuery,
  decideToolCall,
  fetchAnswer,
  resumeQuestion,
  selectQueries,
} from '../conversation/conversationSlice';
import { selectAttachments, type Attachment } from '../upload/uploadSlice';
import { selectConversationId } from '../preferences/preferenceSlice';
import { selectWorkspaceId } from '../workspace/workspaceSlice';

// An answer's Sources row, as the message list draws it.
function OpenSources() {
  const companion = useContext(ChatCompanionContext);
  return (
    <button
      type="button"
      data-testid="open-sources"
      onClick={() => companion?.openSources?.([])}
    />
  );
}

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('SharedAgent', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    getSharedAgent.mockReset();
    redux.values = new Map();
    redux.dispatch.mockReset();
    vi.mocked(addQuery).mockClear();
    vi.mocked(fetchAnswer).mockClear();
    vi.mocked(resumeQuestion).mockClear();
    vi.mocked(decideToolCall).mockClear();
    redux.values.set(selectQueries, []);
    redux.values.set(selectAttachments, []);
    // A shared agent opens in Personal (switching there first from a team).
    redux.values.set(selectWorkspaceId, 'personal');
    composer.props = null;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = () => act(async () => root.render(<SharedAgent />));
  const state = () =>
    container.querySelector<HTMLElement>('[data-slot="empty-state"]');

  it('says the agent is not found on a 404', async () => {
    getSharedAgent.mockResolvedValue({ ok: false, status: 404 });
    await render();
    expect(state()?.dataset.tone).toBe('neutral');
    expect(state()?.textContent).toContain('agents.shared.notFound');
    expect(state()?.querySelector('button')).toBeNull();
  });

  it('shows a failed load as an error with Retry, not "not found"', async () => {
    getSharedAgent.mockRejectedValue(new TypeError('Failed to fetch'));
    await render();
    expect(state()?.dataset.tone).toBe('destructive');
    expect(state()?.textContent).toContain('agents.shared.loadError');
    expect(state()?.textContent).not.toContain('agents.shared.notFound');

    getSharedAgent.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ id: 'a1', name: 'Vendor Due Diligence' }),
    });
    const retry = Array.from(state()!.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    )!;
    await act(async () => retry.click());
    expect(getSharedAgent).toHaveBeenCalledTimes(2);
    expect(state()).toBeNull();
    expect(container.textContent).toContain('Vendor Due Diligence');
  });

  it('treats a 500 as a failed load too', async () => {
    getSharedAgent.mockResolvedValue({ ok: false, status: 500 });
    await render();
    expect(state()?.dataset.tone).toBe('destructive');
  });

  // The runner owns the run, so its files open here as they do in the chat.
  describe('the side panel beside the chat', () => {
    beforeEach(async () => {
      vi.useFakeTimers();
      vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(
        1200,
      );
      redux.values.set(selectConversationId, 'chat-1');
      getSharedAgent.mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ id: 'a1', name: 'Vendor Due Diligence' }),
      });
      await render();
    });
    afterEach(() => {
      vi.useRealTimers();
      vi.restoreAllMocks();
      route.agentId = 'share-token';
      media.isMobile = false;
      media.isDesktop = true;
    });

    const byId = (id: string) =>
      document.querySelector<HTMLElement>(`[data-testid="${id}"]`);
    const press = (el: HTMLElement | null) => act(async () => el!.click());
    const panel = () =>
      container.querySelector<HTMLElement>('[data-slot="side-panel"]');
    const split = () => byId('messages')?.dataset.split;
    const close = () =>
      press(container.querySelector('[aria-label="sidePanel.close"]'));
    const settle = () => act(async () => vi.advanceTimersByTime(300));

    it('opens a file at half, next to a chat that stays live', async () => {
      const card = byId('open-artifact')!;
      card.focus();
      await press(card);
      expect(byId('artifact-panel')!.textContent).toBe('run-file');
      expect(panel()!.dataset.width).toBe('600');
      expect(panel()!.closest('[role="dialog"]')).toBeNull();
      expect(panel()!.previousElementSibling!.contains(byId('messages'))).toBe(
        true,
      );

      const x = container.querySelector<HTMLElement>(
        '[aria-label="sidePanel.close"]',
      )!;
      x.focus();
      await press(x);
      expect(document.activeElement).toBe(card);
    });

    it('opens sources there too, at their own width', async () => {
      await press(byId('open-sources'));
      expect(panel()!.contains(byId('sources-panel'))).toBe(true);
      expect(panel()!.dataset.width).toBe('480');
    });

    it('gives the chat its wide columns back once the panel has shrunk out', async () => {
      expect(split()).toBe('false');
      await press(byId('open-artifact'));
      expect(split()).toBe('true');
      await close();
      expect(split()).toBe('true');
      await settle();
      expect(split()).toBe('false');
    });

    it('closes when another chat opens', async () => {
      await press(byId('open-artifact'));
      redux.values.set(selectConversationId, 'chat-2');
      await render();
      expect(panel()!.dataset.state).toBe('closed');
      await settle();
      expect(panel()).toBeNull();
    });

    it('stays open when the new chat gets its id', async () => {
      redux.values.set(selectConversationId, null);
      redux.values.set(selectQueries, [{ prompt: 'The brief, please' }]);
      await render();
      await press(byId('open-artifact'));
      redux.values.set(selectConversationId, 'chat-3');
      await render();
      expect(panel()!.dataset.state).toBe('open');
    });

    // Loading the agent takes the panel away before it has shrunk out.
    it("closes when another agent opens, whose chat isn't squeezed", async () => {
      redux.values.set(selectConversationId, null);
      await render();
      await press(byId('open-artifact'));
      route.agentId = 'another-token';
      await render();
      expect(getSharedAgent).toHaveBeenCalledTimes(2);
      expect(byId('messages')).not.toBeNull();
      expect(panel()).toBeNull();
      expect(split()).toBe('false');
    });

    it('stays a sheet on a phone', async () => {
      media.isMobile = true;
      media.isDesktop = false;
      await press(byId('open-artifact'));
      expect(panel()).toBeNull();
      expect(
        byId('artifact-panel')!.closest('[data-slot="sheet-content"]'),
      ).not.toBeNull();
    });
  });

  const file = (status: Attachment['status']): Attachment => ({
    id: 'a1',
    fileName: 'rates.pdf',
    progress: status === 'completed' ? 100 : 40,
    status,
    taskId: 't1',
    attachmentId: 'att-1',
  });

  // Sending now would go without the file still uploading; the composer's
  // armed send waits for it instead.
  it('queues a starter into the composer while a file uploads, then sends it', async () => {
    const question = 'Which carriers renew this month?';
    const props = () => composer.props as ComposerProps;
    redux.values.set(selectAttachments, [file('uploading')]);
    getSharedAgent.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ id: 'a1', name: 'Vendor', starters: [question] }),
    });
    await render();
    await act(async () =>
      container
        .querySelector<HTMLButtonElement>('[data-testid="starter"]')!
        .click(),
    );
    expect(addQuery).not.toHaveBeenCalled();
    expect(props().queuedQuestion).toBe(question);

    await act(async () => props().onQueuedQuestionConsumed?.());
    expect(props().queuedQuestion).toBeNull();

    // The file is ready: the composer flushes the armed question.
    redux.values.set(selectAttachments, [file('completed')]);
    await render();
    await act(async () => props().onSubmit(question));
    expect(addQuery).toHaveBeenCalledWith({ prompt: question });
  });

  // The chat runs in the agent's workspace: a member of its team chats in
  // that team, anyone else in Personal; the server refuses any other.
  describe("the agent's workspace", () => {
    const follows = () =>
      redux.dispatch.mock.calls
        .map(([action]) => action)
        .filter((action) => action?.type === 'test/follow')
        .map((action) => action.workspace);
    const serve = (workspace?: unknown) =>
      getSharedAgent.mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ id: 'a1', name: 'Vendor', workspace }),
      });
    // `switched` is what the follow resolves to.
    const following = (switched: boolean) =>
      redux.dispatch.mockImplementation((action) =>
        action?.type === 'test/follow' ? Promise.resolve(switched) : action,
      );
    const team = { kind: 'team', team_id: 't1' };

    it("takes a member of the agent's team there before the chat shows", async () => {
      following(true);
      serve(team);
      await render();
      expect(follows()).toEqual([team]);
      expect(composer.props).toBeNull();

      redux.values.set(selectWorkspaceId, 't1');
      await render();
      expect(composer.props).not.toBeNull();
      expect(redux.dispatch).toHaveBeenCalledWith(
        expect.objectContaining({ type: 'preference/setSelectedAgent' }),
      );
    });

    it("lets a member chat at once from the agent's team", async () => {
      redux.values.set(selectWorkspaceId, 't1');
      serve(team);
      await render();
      expect(follows()).toEqual([]);
      expect(composer.props).not.toBeNull();
    });

    it('keeps anyone else in Personal, switching there from a team', async () => {
      following(true);
      redux.values.set(selectWorkspaceId, 't1');
      serve();
      await render();
      expect(follows()).toEqual([{ kind: 'personal' }]);
      expect(composer.props).toBeNull();
    });

    it('shows the chat where it is when the app cannot follow', async () => {
      following(false);
      serve(team);
      await render();
      expect(follows()).toEqual([team]);
      expect(composer.props).not.toBeNull();
    });
  });

  // The page asks for question cards (it sends through the chat's slice), so
  // its cards and composer answer them, resuming the paused turn.
  describe('clarifying questions', () => {
    const waiting = [
      {
        prompt: 'Plan the trip',
        tool_calls: [
          {
            call_id: 'call-1',
            tool_name: 'ask_user',
            action_name: 'ask_user',
            arguments: {},
            status: 'awaiting_answer',
            expires_at: '2099-06-01T10:11:12.123456+00:00',
            questions: [{ id: 'q1', text: 'Size?', options: [] }],
          },
        ],
      },
    ];
    const load = async () => {
      getSharedAgent.mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ id: 'a1', name: 'Vendor' }),
      });
      await render();
    };

    it("resumes the turn with the cards' answers", async () => {
      redux.values.set(selectQueries, waiting);
      await load();
      const cards = container.querySelector<HTMLButtonElement>(
        '[data-testid="answer-cards"]',
      );
      expect(cards).not.toBeNull();
      await act(async () => cards!.click());
      expect(resumeQuestion).toHaveBeenCalledWith({
        callId: 'call-1',
        action: { answer: 'Size → Large' },
      });
    });

    it('answers the waiting questions from the composer', async () => {
      redux.values.set(selectQueries, waiting);
      await load();
      const props = composer.props as ComposerProps;
      expect(props.placeholder).toBe('questions.typeAnswer');
      await act(async () => props.onSubmit('  Large  '));
      expect(resumeQuestion).toHaveBeenCalledWith({
        callId: 'call-1',
        action: { answer: 'Large' },
      });
      expect(addQuery).not.toHaveBeenCalled();
      expect(fetchAnswer).not.toHaveBeenCalled();
    });

    it('guards a new message with files while a question is pending', async () => {
      redux.values.set(selectQueries, waiting);
      redux.values.set(selectAttachments, [file('completed')]);
      await load();
      const props = composer.props as ComposerProps;
      expect(props.confirmSend).toBeDefined();
      await act(async () =>
        props.confirmSend!(() => props.onSubmit('New task')),
      );
      expect(fetchAnswer).not.toHaveBeenCalled();
      expect(document.body.textContent).toContain(
        'conversation.toolApproval.skipWarning',
      );
      const confirm = Array.from(document.querySelectorAll('button')).find(
        (button) =>
          button.textContent === 'conversation.toolApproval.sendAnyway',
      );
      await act(async () => confirm!.click());
      expect(fetchAnswer).toHaveBeenCalledWith(
        expect.objectContaining({
          question: 'New task',
          skipPauseExpiresAt: waiting[0].tool_calls[0].expires_at,
        }),
      );
    });

    it('starts a new turn when nothing waits', async () => {
      await load();
      const props = composer.props as ComposerProps;
      expect(props.placeholder).toBeUndefined();
      await act(async () => props.onSubmit('Hello'));
      expect(resumeQuestion).not.toHaveBeenCalled();
      expect(addQuery).toHaveBeenCalledWith({ prompt: 'Hello' });
    });
  });
  // A visitor's own message paused the turn, so their Approve and Deny
  // resume it, as in the chat (the slice holds each decision until the
  // turn's other cards are decided, then sends them together).
  describe('tool approvals', () => {
    const load = async () => {
      getSharedAgent.mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ id: 'a1', name: 'Vendor' }),
      });
      await render();
    };
    const click = (id: string) => {
      const button = container.querySelector<HTMLButtonElement>(
        `[data-testid="${id}"]`,
      );
      expect(button).not.toBeNull();
      return act(async () => button!.click());
    };

    it('approves a waiting call', async () => {
      await load();
      await click('approve-call');
      expect(decideToolCall).toHaveBeenCalledWith({
        callId: 'call-2',
        decision: 'approved',
        comment: undefined,
      });
      expect(redux.dispatch).toHaveBeenCalledWith(
        expect.objectContaining({ type: 'decideToolCall' }),
      );
    });

    it('denies a waiting call with its comment', async () => {
      await load();
      await click('deny-call');
      expect(decideToolCall).toHaveBeenCalledWith({
        callId: 'call-2',
        decision: 'denied',
        comment: 'Not this vendor',
      });
    });
  });
});
