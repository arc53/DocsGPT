import type { Attachment } from '../../upload/uploadSlice';
import {
  addToComposerDraft,
  attachmentsForDraft,
  canMoveComposerDraft,
  composerDraftKey,
  DRAFT_TTL_MS,
  loadComposerDraft,
  pruneComposerDrafts,
  saveComposerDraft,
} from './composerDraft';

const tokenFor = (sub: string) =>
  `h.${btoa(JSON.stringify({ sub })).replace(/=+$/, '')}.s`;

const att = (over: Partial<Attachment> = {}): Attachment => ({
  id: 'c1',
  fileName: 'notes.pdf',
  progress: 100,
  status: 'completed',
  taskId: 't1',
  attachmentId: 'srv-1',
  ...over,
});

describe('composerDraft', () => {
  beforeEach(() => localStorage.clear());

  it('keeps the text and the uploaded files, without transient fields', () => {
    saveComposerDraft(
      'k',
      'Summarise this',
      [
        att({ activity: 3, errorMessage: 'old' }),
        att({ id: 'c2', status: 'uploading', progress: 40 }),
        att({ id: 'c3', status: 'failed' }),
        // Completed but never known to the server: it cannot be sent later.
        att({ id: 'c4', attachmentId: undefined }),
      ],
      1000,
    );

    expect(loadComposerDraft('k', 1000)).toEqual({
      text: 'Summarise this',
      attachments: [
        {
          id: 'c1',
          fileName: 'notes.pdf',
          progress: 100,
          status: 'completed',
          taskId: 't1',
          attachmentId: 'srv-1',
        },
      ],
      savedAt: 1000,
    });
  });

  it('keeps a draft of files alone, and removes an empty one', () => {
    saveComposerDraft('k', '  ', [att()]);
    expect(loadComposerDraft('k')?.attachments).toHaveLength(1);

    saveComposerDraft('k', '', []);
    expect(localStorage.getItem('k')).toBeNull();
  });

  it('expires a draft after a week and prunes expired drafts', () => {
    const fresh = composerDraftKey({
      token: null,
      conversationId: 'fresh',
    });
    const old = composerDraftKey({
      token: null,
      conversationId: 'old',
    });
    saveComposerDraft(old, 'old', [], 0);
    saveComposerDraft(fresh, 'fresh', [], DRAFT_TTL_MS);
    localStorage.setItem('unrelated', 'kept');

    pruneComposerDrafts(DRAFT_TTL_MS + 1);

    expect(localStorage.getItem(old)).toBeNull();
    expect(loadComposerDraft(fresh, DRAFT_TTL_MS + 1)?.text).toBe('fresh');
    expect(localStorage.getItem('unrelated')).toBe('kept');
  });

  it('ignores a stored value that is not a draft', () => {
    localStorage.setItem('k', '{"text": 1}');
    expect(loadComposerDraft('k')).toBeNull();
    localStorage.setItem('k', 'not json');
    expect(loadComposerDraft('k')).toBeNull();
  });

  it('keys drafts by user, and a new chat by its agent', () => {
    const key = (over: Partial<Parameters<typeof composerDraftKey>[0]>) =>
      composerDraftKey({
        token: tokenFor('ana'),
        conversationId: null,
        ...over,
      });

    expect(key({ token: tokenFor('ben') })).not.toBe(key({}));
    expect(key({ agentId: 'a1' })).not.toBe(key({}));
    expect(key({ conversationId: 'c1' })).toBe(
      key({ conversationId: 'c1', agentId: 'a1' }),
    );
  });

  it('moves a draft only from a new chat to the id the server gave it', () => {
    const key = (sub: string | null, conversationId: string | null) =>
      composerDraftKey({
        token: sub ? tokenFor(sub) : null,
        conversationId,
      });

    expect(canMoveComposerDraft(key('ana', null), key('ana', 'c1'))).toBe(true);
    // Another reader, or a switch between two chats, opens that draft.
    expect(canMoveComposerDraft(key('ana', null), key('ben', 'c1'))).toBe(
      false,
    );
    expect(canMoveComposerDraft(key('ana', null), key(null, 'c1'))).toBe(false);
    expect(canMoveComposerDraft(key('ana', 'c0'), key('ana', 'c1'))).toBe(
      false,
    );
    expect(canMoveComposerDraft(key('ana', 'c1'), key('ana', null))).toBe(
      false,
    );
    // A chat that already has a draft is not one the server just created.
    saveComposerDraft(key('ana', 'c1'), 'kept', []);
    expect(canMoveComposerDraft(key('ana', null), key('ana', 'c1'))).toBe(
      false,
    );
    // A reader id may hold a colon, as some identity providers' ids do.
    expect(
      canMoveComposerDraft(key('oidc:ana', null), key('oidc:ana', 'c2')),
    ).toBe(true);
  });

  it('keeps each chat to its own files', () => {
    const files = [
      att({ id: 'mine', draftKey: 'k' }),
      att({ id: 'theirs', draftKey: 'other' }),
      att({ id: 'unowned' }),
    ];

    // A file attached where no chat keeps drafts belongs to no chat.
    expect(attachmentsForDraft(files, 'k').map((a) => a.id)).toEqual(['mine']);
    // Saving keeps what the caller passes, except another chat's files.
    saveComposerDraft('k', 'text', files, 1000);
    expect(loadComposerDraft('k', 1000)?.attachments.map((a) => a.id)).toEqual([
      'mine',
      'unowned',
    ]);
  });

  it('adds a finished file to its chat draft, keeping the text', () => {
    saveComposerDraft('k', 'Half written', [att({ id: 'old' })], 1000);

    addToComposerDraft('k', att({ id: 'new', draftKey: 'k' }), 2000);
    addToComposerDraft('k', att({ id: 'new', draftKey: 'k' }), 2000);
    addToComposerDraft('empty', att({ id: 'solo', draftKey: 'empty' }), 2000);

    expect(loadComposerDraft('k', 2000)?.text).toBe('Half written');
    expect(loadComposerDraft('k', 2000)?.attachments.map((a) => a.id)).toEqual([
      'old',
      'new',
    ]);
    expect(
      loadComposerDraft('empty', 2000)?.attachments.map((a) => a.id),
    ).toEqual(['solo']);
  });
});
