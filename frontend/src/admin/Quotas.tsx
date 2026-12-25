import { StatusTag } from '@/components/ui/status-mark';
import { ACTIONS } from '@/components/ui/actions';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import adminService, { type QuotaScope } from '../api/services/adminService';
import SearchInput from '../components/SearchInput';
import { Alert, AlertDescription, AlertTitle } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { Modal } from '../components/ui/modal';
import { Pagination } from '../components/ui/pagination';
import { SectionHeader } from '../components/ui/section-header';

import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableRow,
} from '../components/ui/table';
import { useDebouncedValue } from '../hooks';
import { selectToken } from '../preferences/preferenceSlice';
import { LoadingState } from '@/components/ui/loading-state';
import {
  LoadError,
  UserIdentity,
  fmtDate,
  fmtNumber,
  fmtRelative,
  userName,
} from './AdminUI';
import useQuotaEditor, { BucketPicker } from './QuotaEditor';
import TeamPicker, { type PickedTeam } from './TeamPicker';
import {
  bucketLabel,
  describeBudget,
  type QuotaBucket,
  type QuotaPolicy,
} from './quotaUtils';

type UserPolicy = QuotaPolicy & { email?: string | null };

type TeamPolicy = QuotaPolicy & {
  team_name?: string | null;
  team_slug?: string | null;
  member_count?: number | null;
};

type Editing = {
  scope: QuotaScope;
  subjectId: string | null;
  title: string;
  policy: QuotaPolicy | null;
};

const HINTS: Record<QuotaScope, string> = {
  instance:
    'Applies to every user that no team allowance or user override covers.',
  team: 'Each member gets this allowance; it is not a shared pool. A member of several teams gets the most generous one.',
  user: 'Overrides team allowances and the instance default for this user.',
};

// React escapes on render; i18next's own escaping would mangle model ids
// such as `org/model` into `org&#x2F;model`.
const NO_ESCAPE = { interpolation: { escapeValue: false } } as const;

function PolicyCells({ policy }: { policy: QuotaPolicy }) {
  return (
    <>
      <TableCell className="tabular-nums">
        {describeBudget(policy.token_limit, policy.token_unlimited, 'tokens')}
      </TableCell>
      <TableCell className="tabular-nums">
        {describeBudget(policy.cost_limit_usd, policy.cost_unlimited, 'cost')}
      </TableCell>
      <TableCell
        className="text-muted-foreground max-w-56 truncate"
        title={policy.note || undefined}
      >
        {policy.note || '—'}
      </TableCell>
      <TableCell className="text-muted-foreground whitespace-nowrap">
        {fmtRelative(policy.updated_at)}
      </TableCell>
    </>
  );
}

/** Rows per table page; search and the pager appear past one page. */
const QUOTA_PAGE_SIZE = 25;

export default function Quotas() {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const [data, setData] = useState<any | null>(null);
  // The bucket `data` was read for, set with it; null once a save made it stale.
  // Until it matches the picked bucket, no editor opens from `data`.
  const [dataBucket, setDataBucket] = useState<QuotaBucket | null>(null);
  const [loading, setLoading] = useState(true);
  const [editing, setEditing] = useState<Editing | null>(null);
  const [teamPick, setTeamPick] = useState<PickedTeam | null>(null);
  // Every list shows this bucket's policies, and the editor edits it.
  const [bucket, setBucket] = useState<QuotaBucket>('all');
  // Each table pages and searches on the server, on its own.
  const [teamsPage, setTeamsPage] = useState(1);
  const [usersPage, setUsersPage] = useState(1);
  const [teamsQuery, setTeamsQuery] = useState('');
  const [usersQuery, setUsersQuery] = useState('');
  const teamsQ = useDebouncedValue(teamsQuery.trim(), 300);
  const usersQ = useDebouncedValue(usersQuery.trim(), 300);
  // The unfiltered sizes, which decide whether a table gets search at all.
  const [teamsAll, setTeamsAll] = useState(0);
  const [usersAll, setUsersAll] = useState(0);

  const requestId = useRef(0);
  const load = useCallback(async () => {
    const id = ++requestId.current;
    setLoading(true);
    try {
      const res = await adminService.getQuotas(token, {
        teamsPage,
        usersPage,
        pageSize: QUOTA_PAGE_SIZE,
        teamsQ,
        usersQ,
        bucket,
      });
      const body = await res.json().catch(() => ({ success: false }));
      if (id !== requestId.current) return;
      // Removing the last row on the last page: the reload of that page is
      // empty, so step back to the new last page (which loads again).
      const pastEnd = (rows: unknown, total: unknown, page: number) =>
        page > 1 &&
        Array.isArray(rows) &&
        rows.length === 0 &&
        typeof total === 'number' &&
        total > 0;
      if (body?.success) {
        const teamsBack = pastEnd(body.teams, body.teams_total, teamsPage);
        const usersBack = pastEnd(body.users, body.users_total, usersPage);
        if (teamsBack)
          setTeamsPage(Math.ceil(body.teams_total / QUOTA_PAGE_SIZE));
        if (usersBack)
          setUsersPage(Math.ceil(body.users_total / QUOTA_PAGE_SIZE));
        if (teamsBack || usersBack) return;
      }
      setData(body);
      setDataBucket(bucket);
      if (body?.success) {
        if (!teamsQ) setTeamsAll(body.teams_total ?? 0);
        if (!usersQ) setUsersAll(body.users_total ?? 0);
      }
    } catch {
      if (id === requestId.current) {
        setData({ success: false });
        setDataBucket(null);
      }
    } finally {
      if (id === requestId.current) setLoading(false);
    }
  }, [token, teamsPage, usersPage, teamsQ, usersQ, bucket]);

  useEffect(() => {
    load();
  }, [load]);

  // The server lists the picked bucket only. The filter keeps the previous
  // bucket's rows, still shown while the new ones load, from being edited as
  // this bucket.
  const ofBucket = (p: QuotaPolicy) => p.bucket === bucket;
  // A missing instance policy means "none" only in an answer for this bucket;
  // opening the editor on an older answer would overwrite the stored policy.
  const current = dataBucket === bucket;
  const instancePolicy: QuotaPolicy | null = current
    ? ((data?.instance ?? []).find(ofBucket) ?? null)
    : null;
  const teamPolicies: TeamPolicy[] = (data?.teams ?? []).filter(ofBucket);
  const userPolicies: UserPolicy[] = (data?.users ?? []).filter(ofBucket);

  const editor = useQuotaEditor({
    open: !!editing,
    scope: editing?.scope ?? 'instance',
    subjectId: editing?.subjectId ?? null,
    bucket,
    policy: editing?.policy ?? null,
    inheritHint: editing ? HINTS[editing.scope] : '',
    onSaved: () => {
      setEditing(null);
      setTeamPick(null);
      setDataBucket(null);
      load();
    },
    onCancel: () => setEditing(null),
  });
  if (data === null && loading) return <LoadingState fill="block" />;
  if (!data?.success)
    return <LoadError message="Failed to load quotas." onRetry={load} />;

  const disabledTag = (policy: QuotaPolicy) =>
    policy.enabled ? null : <StatusTag level="warning" label="Disabled" />;
  const pickBucket = (next: QuotaBucket) => {
    setBucket(next);
    setTeamsPage(1);
    setUsersPage(1);
    setTeamPick(null);
  };
  const inBucket = bucket === 'all' ? '' : ` for ${bucketLabel(bucket)}`;

  return (
    <div className="flex flex-col gap-8">
      <p className="text-muted-foreground text-sm">
        Usage is counted per user over each calendar {data.period} (UTC). The
        current window resets {fmtDate(data.resets_at)}. A request is refused
        once a budget is used up; the request that crosses it still completes.
      </p>

      <BucketPicker
        value={bucket}
        onChange={pickBucket}
        counts={data.bucket_counts}
      />

      {(data.unpriced_models ?? []).length > 0 ? (
        <Alert variant="warning" role="note">
          <AlertTitle>{t('admin.quotas.unpriced.title')}</AlertTitle>
          <AlertDescription>
            <p>
              {t('admin.quotas.unpriced.body', {
                period: data.period,
                models: (data.unpriced_models as any[])
                  .map((m) =>
                    t('admin.quotas.unpriced.model', {
                      model: m.model_id,
                      tokens: fmtNumber(m.tokens),
                      ...NO_ESCAPE,
                    }),
                  )
                  .join(', '),
                ...NO_ESCAPE,
              })}
            </p>
          </AlertDescription>
        </Alert>
      ) : null}

      <section>
        <SectionHeader
          title="Instance default"
          actions={
            <Button
              place="row"
              variant="outline"
              disabled={!current}
              onClick={() =>
                setEditing({
                  scope: 'instance',
                  subjectId: null,
                  title: 'Instance default',
                  policy: instancePolicy,
                })
              }
            >
              <ACTIONS.edit.icon />
              {instancePolicy ? 'Edit' : 'Set default'}
            </Button>
          }
        />
        <p className="text-muted-foreground mt-1 text-sm">
          {!current
            ? 'Loading…'
            : instancePolicy
              ? `${instancePolicy.enabled ? '' : 'Disabled · '}Tokens: ${describeBudget(instancePolicy.token_limit, instancePolicy.token_unlimited, 'tokens')} · Cost: ${describeBudget(instancePolicy.cost_limit_usd, instancePolicy.cost_unlimited, 'cost')}`
              : bucket === 'all'
                ? 'No default: users without a team allowance or override are unlimited.'
                : `No default${inBucket}: users without a team allowance or override in it are limited only by All traffic.`}
        </p>
      </section>

      <section>
        <SectionHeader
          title="Team allowances"
          actions={
            <div className="flex flex-wrap items-center gap-2">
              {teamsAll > QUOTA_PAGE_SIZE && (
                <SearchInput
                  className="w-full sm:w-56"
                  placeholder="Search teams"
                  value={teamsQuery}
                  onChange={(e) => {
                    setTeamsQuery(e.target.value);
                    setTeamsPage(1);
                  }}
                />
              )}
              <TeamPicker
                value={teamPick}
                onChange={setTeamPick}
                token={token}
                bucket={bucket}
              />
              <Button
                place="form"
                variant="outline"
                disabled={!teamPick}
                onClick={() => {
                  if (!teamPick) return;
                  setEditing({
                    scope: 'team',
                    subjectId: teamPick.id,
                    title: teamPick.name,
                    policy: null,
                  });
                }}
              >
                <ACTIONS.add.icon />
                Add allowance
              </Button>
            </div>
          }
        />
        {teamPolicies.length === 0 ? (
          <p className="text-muted-foreground mt-1 text-sm">
            {teamsQ
              ? 'No team matches.'
              : `No team has an allowance${inBucket}.`}
          </p>
        ) : (
          <TableContainer className="mt-3">
            <Table>
              <TableHead>
                <TableRow>
                  <TableHeader>Team</TableHeader>
                  <TableHeader>Members</TableHeader>
                  <TableHeader>Tokens</TableHeader>
                  <TableHeader>Cost</TableHeader>
                  <TableHeader>Note</TableHeader>
                  <TableHeader>Updated</TableHeader>
                  <TableHeader className="text-right">Actions</TableHeader>
                </TableRow>
              </TableHead>
              <TableBody>
                {teamPolicies.map((policy) => (
                  <TableRow key={`${policy.subject_id}:${policy.bucket}`}>
                    <TableCell>
                      <span className="mr-2">
                        {policy.team_name ?? policy.subject_id}
                      </span>
                      {disabledTag(policy)}
                    </TableCell>
                    <TableCell className="tabular-nums">
                      {fmtNumber(policy.member_count)}
                    </TableCell>
                    <PolicyCells policy={policy} />
                    <TableCell className="text-right">
                      <Button
                        place="row"
                        variant="outline"
                        disabled={!current}
                        onClick={() =>
                          setEditing({
                            scope: 'team',
                            subjectId: policy.subject_id,
                            title: policy.team_name ?? 'Team',
                            policy,
                          })
                        }
                      >
                        <ACTIONS.edit.icon />
                        Edit
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        )}
        <Pagination
          page={teamsPage}
          pageSize={QUOTA_PAGE_SIZE}
          total={data.teams_total ?? teamPolicies.length}
          onPageChange={setTeamsPage}
          rangeLabel={({ from, to, total }) =>
            `${fmtNumber(from)}–${fmtNumber(to)} of ${fmtNumber(total)} teams`
          }
        />
      </section>

      <section>
        <SectionHeader
          title="User overrides"
          actions={
            usersAll > QUOTA_PAGE_SIZE ? (
              <SearchInput
                className="w-full sm:w-56"
                placeholder="Search users"
                value={usersQuery}
                onChange={(e) => {
                  setUsersQuery(e.target.value);
                  setUsersPage(1);
                }}
              />
            ) : null
          }
        />
        {userPolicies.length === 0 ? (
          <p className="text-muted-foreground mt-1 text-sm">
            {usersQ
              ? 'No user matches.'
              : `No user has an override${inBucket}. Add one from a user's menu on the Users tab.`}
          </p>
        ) : (
          <TableContainer className="mt-3">
            <Table>
              <TableHead>
                <TableRow>
                  <TableHeader>User</TableHeader>
                  <TableHeader>Tokens</TableHeader>
                  <TableHeader>Cost</TableHeader>
                  <TableHeader>Note</TableHeader>
                  <TableHeader>Updated</TableHeader>
                  <TableHeader className="text-right">Actions</TableHeader>
                </TableRow>
              </TableHead>
              <TableBody>
                {userPolicies.map((policy) => (
                  <TableRow key={`${policy.subject_id}:${policy.bucket}`}>
                    <TableCell>
                      <div className="flex items-start gap-2">
                        <UserIdentity
                          userId={policy.subject_id ?? ''}
                          email={policy.email}
                        />
                        {disabledTag(policy)}
                      </div>
                    </TableCell>
                    <PolicyCells policy={policy} />
                    <TableCell className="text-right">
                      <Button
                        place="row"
                        variant="outline"
                        disabled={!current}
                        onClick={() =>
                          setEditing({
                            scope: 'user',
                            subjectId: policy.subject_id,
                            title: policy.subject_id
                              ? userName(policy.subject_id, policy.email)
                              : 'User',
                            policy,
                          })
                        }
                      >
                        <ACTIONS.edit.icon />
                        Edit
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        )}
        <Pagination
          page={usersPage}
          pageSize={QUOTA_PAGE_SIZE}
          total={data.users_total ?? userPolicies.length}
          onPageChange={setUsersPage}
          rangeLabel={({ from, to, total }) =>
            `${fmtNumber(from)}–${fmtNumber(to)} of ${fmtNumber(total)} users`
          }
        />
      </section>

      <Modal
        open={editing !== null}
        onOpenChange={(open) => {
          if (!open) setEditing(null);
        }}
        title={
          editing
            ? `Quota · ${editing.title} · ${bucketLabel(bucket)}`
            : 'Quota'
        }
        isPerformingTask={editor.busy}
        footer={editor.footer}
      >
        {editing && editor.body}
      </Modal>
    </div>
  );
}
