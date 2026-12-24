import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { Alert, AlertAction, AlertDescription } from '../components/ui/alert';
import { Pagination } from '../components/ui/pagination';
import { Spinner } from '../components/ui/spinner';
import ConfirmationModal from '../modals/ConfirmationModal';
import { selectToken } from '../preferences/preferenceSlice';
import { formatBytes } from '../utils/stringUtils';
import { s3SkippedStatus, type SourceS3Skipped } from './sourceStatus';

const key = 'settings.sources.s3Skipped';
const rows = 5;
/** Why a file was skipped, for the reasons with no limit to name. */
const reasons = {
  excluded_type: 'excludedType',
  image_ocr_off: 'imageOcrOff',
  no_text: 'noText',
  undecodable: 'undecodable',
} as const;

type SkippedFile = {
  path: string;
  reason: 'file_too_big' | keyof typeof reasons;
  limit?: number;
  retained: boolean;
  revision?: string;
};
type Listing = { total: number; retained: number; files: SkippedFile[] };
type Copy = { path: string; revision: string };

/** The names live in the source's manifest, fetched one page at a time only when the source is open. */
export default function S3SkippedNotice({
  sourceId,
  summary,
  canEdit,
  onChanged,
}: {
  sourceId: string;
  summary: SourceS3Skipped;
  canEdit: boolean;
  onChanged: () => void;
}) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [page, setPage] = useState(1);
  const [attempt, setAttempt] = useState(0);
  const [listing, setListing] = useState<Listing | 'failed' | null>(null);
  const [copy, setCopy] = useState<Copy | null>(null);
  const refreshedEmpty = useRef(false);
  const reload = () => setAttempt((n) => n + 1);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setListing(null);
    userService
      .getS3Skipped(sourceId, page, rows, token, signal)
      .then(async (response) => {
        const data = await response.json();
        if (signal.aborted) return;
        if (!response.ok || !data?.success) return setListing('failed');
        const last = Math.max(1, Math.ceil(data.total / rows));
        if (page > last) return setPage(last);
        setListing(data);
        // A newer sync can clear the last skip while the source card still has its old counts.
        if (data.total === 0 && !refreshedEmpty.current) {
          refreshedEmpty.current = true;
          onChanged();
        }
      })
      .catch(() => {
        if (!signal.aborted) setListing('failed');
      });
    return () => controller.abort();
  }, [sourceId, summary, page, token, attempt]);

  const remove = async () => {
    if (!copy || !canEdit) return;
    const response = await userService.removeS3Copy(sourceId, copy, token);
    const result = await response.json();
    if (!response.ok || !result?.success) {
      if (result?.code === 'stale_copy') reload();
      throw new Error(result?.code);
    }
    reload();
    onChanged();
  };
  const loaded = listing && listing !== 'failed' ? listing : null;
  if (loaded?.total === 0 && !copy) return null;
  const status = s3SkippedStatus(
    t,
    loaded ? { files: loaded.total, retained: loaded.retained } : summary,
  );

  return (
    <>
      <Alert
        variant="warning"
        role="note"
        className="mb-4"
        data-source-status="s3Skipped"
      >
        <AlertDescription className="min-w-0">
          <p>
            {status.text} {status.hint}
          </p>
          {listing === null && (
            <Spinner className="mt-2" size="xs" label={t('loading')} />
          )}
          {listing === 'failed' && (
            <p>
              {t(`${key}.loadFailed`)}{' '}
              <AlertAction onClick={reload}>{t('actions.retry')}</AlertAction>
            </p>
          )}
          {loaded && (
            <>
              <ul className="mt-2 space-y-2">
                {loaded.files.map(
                  ({ path, reason, limit, retained, revision }) => (
                    <li
                      key={path}
                      className="flex flex-wrap items-baseline gap-x-3 gap-y-1"
                    >
                      <div className="min-w-0 flex-1 wrap-anywhere">
                        <bdi className="font-medium whitespace-pre-wrap">
                          {path}
                        </bdi>{' '}
                        {reason === 'file_too_big'
                          ? t(`${key}.tooLarge`, {
                              limit: formatBytes(limit ?? null),
                            })
                          : t(`${key}.${reasons[reason]}`)}{' '}
                        {t(retained ? `${key}.retained` : `${key}.notIndexed`)}
                      </div>
                      {canEdit && retained && revision && (
                        <AlertAction
                          aria-label={t(`${key}.removeNamed`, {
                            name: path,
                            interpolation: { escapeValue: false },
                          })}
                          onClick={() => setCopy({ path, revision })}
                        >
                          {t(`${key}.remove`)}
                        </AlertAction>
                      )}
                    </li>
                  ),
                )}
              </ul>
              <Pagination
                page={page}
                pageSize={rows}
                total={loaded.total}
                onPageChange={setPage}
              />
            </>
          )}
        </AlertDescription>
      </Alert>
      {canEdit && (
        <ConfirmationModal
          variant="destructive"
          message={t(`${key}.confirm`, {
            name: copy?.path ?? '',
            interpolation: { escapeValue: false },
          })}
          description={t(`${key}.consequence`)}
          modalState={copy ? 'ACTIVE' : 'INACTIVE'}
          setModalState={(state) => state === 'INACTIVE' && setCopy(null)}
          handleSubmit={remove}
          submitLabel={t('actions.remove')}
          error={(error) =>
            error instanceof Error && error.message === 'stale_copy'
              ? t(`${key}.changed`)
              : t(`${key}.removeFailed`)
          }
        />
      )}
    </>
  );
}
