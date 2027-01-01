import { useEffect } from 'react';

import ArtifactPanel from '../components/ArtifactPanel';
import { SidePanel } from '../components/ui/side-panel';
import { opensAsFile } from './artifactCards';
import { promptIndexForArtifactVersion } from './artifactPrompts';
import ArtifactsPanel from './ArtifactsPanel';
import type { Query } from './conversationModels';
import SourcesPanel from './SourcesPanel';
import type {
  ChatCompanion,
  useChatCompanionSlot,
} from './useChatCompanionSlot';

/**
 * A file needs a page's width, so it opens at half and keeps a width of its
 * own. The list of an answer's files does too, or the panel would jump when
 * one opens from it.
 */
function isFileWide(companion: ChatCompanion | null): boolean {
  if (!companion || companion.kind === 'sources') return false;
  return companion.open ? opensAsFile(companion.open) : true;
}

/**
 * A chat's one docked slot: an artifact, an answer's list of them, or its
 * sources. Place it right after the page, in a `relative flex` row.
 *
 * Args:
 *   slot: The page's `useChatCompanionSlot`.
 *   conversationId: The chat, for the panels' own fetches.
 *   queries: The chat's turns, to find the prompt behind a version.
 */
export default function ChatCompanionPanel({
  slot,
  conversationId,
  queries,
}: {
  slot: ReturnType<typeof useChatCompanionSlot>;
  conversationId: string | null;
  queries: Query[];
}) {
  const { shown, setCompanion, scrollToPrompt, onClosed } = slot;
  const fileWide = isFileWide(shown);
  // A page that takes the panel away while it closes (another agent loads)
  // never hears that it has closed.
  useEffect(() => onClosed, [onClosed]);

  const promptIndexForVersion = (artifactId: string, version: number) =>
    promptIndexForArtifactVersion(queries, artifactId, version);

  return (
    <SidePanel
      variant="docked"
      surface={fileWide ? 'file' : 'artifact'}
      startWidth={fileWide ? 'half' : 'default'}
      open={slot.isOpen}
      onOpenChange={(open) => {
        if (!open) setCompanion(null);
      }}
      onClosed={onClosed}
    >
      {shown?.kind === 'artifact' ? (
        <ArtifactPanel
          // Another artifact or version is a fresh panel: its fetch and the
          // version it opens on are per artifact.
          key={`${shown.open.id}:${shown.open.version ?? ''}`}
          artifactId={shown.open.id}
          toolName={shown.open.toolName}
          version={shown.open.version}
          conversationId={conversationId}
          promptIndexForVersion={promptIndexForVersion}
          onScrollToPrompt={scrollToPrompt}
        />
      ) : shown?.kind === 'artifacts' ? (
        <ArtifactsPanel
          items={shown.items}
          open={shown.open}
          onOpenChange={(open) =>
            setCompanion((current) =>
              current?.kind === 'artifacts' ? { ...current, open } : current,
            )
          }
          conversationId={conversationId}
          promptIndexForVersion={promptIndexForVersion}
          onScrollToPrompt={scrollToPrompt}
        />
      ) : shown?.kind === 'sources' ? (
        <SourcesPanel
          sources={shown.sources}
          answeredAt={shown.answeredAt}
          openIndex={shown.index}
          onOpenIndexChange={(index) =>
            setCompanion((current) =>
              current?.kind === 'sources' ? { ...current, index } : current,
            )
          }
        />
      ) : null}
    </SidePanel>
  );
}
