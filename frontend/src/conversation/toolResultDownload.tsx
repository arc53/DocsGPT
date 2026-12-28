import { Download } from 'lucide-react';
import { createContext, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import conversationService from '../api/services/conversationService';
import { triggerResponseDownload } from '../components/artifactViewUtils';
import { Button } from '../components/ui/button';
import { showActionToast } from '../notifications/actionToastSlice';
import { selectToken } from '../preferences/preferenceSlice';

/**
 * The conversation whose tool results the user may download. Only the user's
 * own chat provides it: a stored result is kept for the user whose turn made
 * it, so a shared chat or a preview has nothing to offer and shows no link.
 */
export const ToolResultConversationContext = createContext<string | null>(null);

/**
 * Says a tool result was too large for the model and offers the whole of it
 * as a download; a failure (an expired result included) is a destructive
 * toast.
 */
export function FullResultNote({
  conversationId,
  resultRef,
}: {
  conversationId: string;
  resultRef: string;
}) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const [downloading, setDownloading] = useState(false);

  const download = async () => {
    setDownloading(true);
    try {
      const response = await conversationService.getToolResult(
        conversationId,
        resultRef,
        token,
      );
      const ok = await triggerResponseDownload(response, `${resultRef}.txt`);
      if (!ok) throw new Error('download failed');
    } catch {
      dispatch(
        showActionToast({
          variant: 'destructive',
          message: t('conversation.inlineSteps.fullResultFailed'),
        }),
      );
    } finally {
      setDownloading(false);
    }
  };

  return (
    <p className="text-muted-foreground flex flex-wrap items-center gap-x-1 text-xs">
      {t('conversation.inlineSteps.fullResultNote')}
      <Button
        type="button"
        variant="link"
        size="text"
        disabled={downloading}
        onClick={download}
      >
        <Download aria-hidden="true" />
        {t('conversation.inlineSteps.downloadFullResult')}
      </Button>
    </p>
  );
}
