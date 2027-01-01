import { useCallback, useMemo, useRef, useState } from 'react';

import { useMediaQuery } from '../hooks';
import type { ArtifactCardItem, OpenArtifactRequest } from './artifactCards';
import type { AnswerSource } from './chatCompanion';

/** What a chat's one docked side panel shows (DESIGN.md "Side panels"). */
export type ChatCompanion =
  | { kind: 'artifact'; open: OpenArtifactRequest }
  // An answer's artifacts; `key` names the answer, `open` is the one
  // showing, null shows the list.
  | {
      kind: 'artifacts';
      key: string;
      items: ArtifactCardItem[];
      open: OpenArtifactRequest | null;
    }
  // `index` is the source whose reader shows; null shows the list.
  | {
      kind: 'sources';
      sources: AnswerSource[];
      index: number | null;
      answeredAt?: string;
    };

/**
 * The state of a chat's one docked slot, for the pages with a live chat (the
 * chat itself and a shared agent's page). `ChatCompanionPanel` draws it.
 *
 * Args:
 *   chatKey: Names the open chat (`useChatKey`); another chat closes the slot.
 *
 * Returns:
 *   `context` for `ChatCompanionContext`, `openArtifact` and
 *   `registerPromptJump` for the message list, `isDocked` while the page
 *   shares its width with the panel, and what the panel reads.
 */
export function useChatCompanionSlot(chatKey: number) {
  const { isMobile } = useMediaQuery();
  const [companion, setCompanion] = useState<ChatCompanion | null>(null);
  const [chat, setChat] = useState(chatKey);
  if (chat !== chatKey) {
    setChat(chatKey);
    setCompanion(null);
  }
  // Keeps the last content, and the width that goes with it, while the
  // panel closes.
  const [shown, setShown] = useState(companion);
  if (companion && companion !== shown) setShown(companion);
  // Until the docked panel has shrunk out, so the columns widen with it.
  const [present, setPresent] = useState(false);
  if (companion && !present) setPresent(true);

  const openArtifact = useCallback(
    (open: OpenArtifactRequest) => setCompanion({ kind: 'artifact', open }),
    [],
  );

  // The artifact showing, whether opened from its card or from a list.
  const shownArtifact = companion?.kind === 'sources' ? null : companion?.open;
  const openArtifactId = shownArtifact?.id ?? null;
  const openArtifactVersion = shownArtifact?.version;
  const openArtifactListKey =
    companion?.kind === 'artifacts' ? companion.key : null;
  const context = useMemo(
    () => ({
      openSources: (
        sources: AnswerSource[],
        index?: number,
        answeredAt?: string,
      ) =>
        setCompanion({
          kind: 'sources',
          sources,
          index: index ?? null,
          answeredAt,
        }),
      openArtifact: openArtifactId
        ? { id: openArtifactId, version: openArtifactVersion }
        : null,
      openArtifactList: (items: ArtifactCardItem[], key: string) =>
        setCompanion({ kind: 'artifacts', key, items, open: null }),
      openArtifactListKey,
      // The open list follows its answer as the answer's files arrive.
      syncArtifactList: (key: string, items: ArtifactCardItem[]) =>
        setCompanion((current) =>
          current?.kind === 'artifacts' &&
          current.key === key &&
          current.items !== items
            ? { ...current, items }
            : current,
        ),
    }),
    [openArtifactId, openArtifactVersion, openArtifactListKey],
  );

  const promptJump = useRef<((index: number) => void) | null>(null);
  const registerPromptJump = useCallback(
    (jump: ((index: number) => void) | null) => {
      promptJump.current = jump;
    },
    [],
  );
  const scrollToPrompt = useCallback((index: number) => {
    promptJump.current?.(index);
  }, []);
  const onClosed = useCallback(() => setPresent(false), []);

  return {
    context,
    openArtifact,
    registerPromptJump,
    isDocked: !isMobile && present,
    isOpen: companion !== null,
    shown,
    setCompanion,
    scrollToPrompt,
    onClosed,
  };
}
