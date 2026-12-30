import { useTranslation } from 'react-i18next';

import { NO_ESCAPE, requestTime } from '../personRequests/format';

/** The saved deadline on a chat approval, Connect or question card. */
export default function AnswerBy({ expiresAt }: { expiresAt?: string }) {
  const { t, i18n } = useTranslation();
  const time = requestTime(expiresAt, i18n.language, 'deadline');
  if (!time) return null;
  return (
    <time dateTime={expiresAt} className="text-muted-foreground block text-xs">
      {t('personRequests.answerByLong', { ...NO_ESCAPE, time })}
    </time>
  );
}
