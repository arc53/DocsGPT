import { ACTIONS } from '@/components/ui/actions';
import { StatusTag } from '@/components/ui/status-mark';
import { ChevronRight } from 'lucide-react';
import { useId, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import SearchInput from '../components/SearchInput';
import { Badge } from '../components/ui/badge';
import { Collapsible } from '../components/ui/collapsible';
import { EmptyState } from '../components/ui/empty-state';
import { IconButton } from '../components/ui/icon-button';
import PermissionGroup, {
  PermissionSelect,
} from '../connectors/PermissionGroup';
import { actionTitle } from '../connectors/i18n';
import {
  InjectionFlagBadge,
  injectionFlagged,
} from '../connectors/injectionWarning';
import type { ActionInjection, ActionPermission } from '../connectors/types';
import { cn, focusRing } from '../lib/utils';
import { formatCount } from '../utils/dateTimeUtils';
import { getMethodBadgeVariant } from '../utils/httpMethodColors';

type ToolAction = {
  name: string;
  description?: string;
  active: boolean;
  require_approval?: boolean;
  access?: 'read' | 'write';
  injection?: ActionInjection;
  method?: string;
  url?: string;
};

const permissionOf = (action: ToolAction): ActionPermission =>
  action.active === false ? 'off' : action.require_approval ? 'ask' : 'always';

// Mirrors action_access on the server. An undeclared access is a write.
function accessOf(action: ToolAction) {
  if (!action.method) return action.access ?? 'write';
  return ['GET', 'HEAD', 'OPTIONS'].includes(action.method.toUpperCase())
    ? 'read'
    : 'write';
}

function ActionRow({
  action,
  rawName,
  open,
  onToggle,
  controls,
  needsValue,
  children,
}: {
  action: ToolAction;
  rawName: string;
  open: boolean;
  onToggle: () => void;
  controls: ReactNode;
  needsValue: boolean;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const bodyId = useId();
  return (
    <div className="border-border @container w-full min-w-0 rounded-xl border">
      <div
        className={cn(
          'border-border flex flex-col gap-3 px-4 py-3 transition-colors @lg:flex-row @lg:items-center',
          open
            ? 'bg-secondary rounded-t-xl border-b'
            : 'hover:bg-accent rounded-xl',
        )}
      >
        <button
          type="button"
          aria-expanded={open}
          aria-controls={bodyId}
          onClick={onToggle}
          className={cn(
            'flex min-w-0 cursor-pointer items-center gap-3 rounded-sm text-left outline-none @lg:flex-1',
            focusRing,
          )}
        >
          <ChevronRight
            aria-hidden
            className={cn(
              'text-muted-foreground size-4 shrink-0 transition-transform duration-200',
              open && 'rotate-90',
            )}
          />
          <span className="flex min-w-0 flex-col items-start gap-1">
            <span className="flex max-w-full flex-wrap items-center gap-2">
              {action.method && (
                <Badge variant={getMethodBadgeVariant(action.method)}>
                  {action.method}
                </Badge>
              )}
              <span
                className="text-foreground text-sm font-semibold wrap-anywhere"
                title={rawName}
              >
                {actionTitle(action.name)}
              </span>
            </span>
            {injectionFlagged(action) && (
              <span className="max-w-full [&_span]:whitespace-normal">
                <InjectionFlagBadge />
              </span>
            )}
            {needsValue && (
              <span className="max-w-full [&_span]:whitespace-normal">
                <StatusTag
                  level="warning"
                  label={t('settings.tools.needsValue')}
                />
              </span>
            )}
            {action.description && (
              <span
                className="text-muted-foreground line-clamp-2 text-sm wrap-anywhere"
                title={action.description}
              >
                {action.description}
              </span>
            )}
          </span>
        </button>
        {controls}
      </div>
      <Collapsible open={open} id={bodyId}>
        {children}
      </Collapsible>
    </div>
  );
}

/** Search and expand individual actions, but always change the entire original group. */
export default function ToolActions<
  Key extends string | number,
  A extends ToolAction,
>({
  items,
  canEdit,
  onPermission,
  onDelete,
  needsValue,
  children,
}: {
  items: { key: Key; action: A }[];
  canEdit: boolean;
  onPermission: (keys: Key[], permission: ActionPermission) => void;
  onDelete?: (key: Key) => void;
  /** Whether to tag an action "Needs a value": a value it must send is empty. */
  needsValue?: (action: A) => boolean;
  children: (action: A, key: Key) => ReactNode;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [expanded, setExpanded] = useState<Set<Key>>(() => new Set());
  const searchable = items.length > 1;
  if (!searchable && query) setQuery('');
  const term = searchable ? query.trim().toLowerCase() : '';
  const groups = (['read', 'write'] as const)
    .map((access) => {
      const all = items.filter(({ action }) => accessOf(action) === access);
      const matches = all
        .filter(({ key, action }) =>
          [
            action.name,
            actionTitle(action.name),
            typeof key === 'string' ? key : '',
            action.description,
            action.url,
          ].some((value) => value?.toLowerCase().includes(term)),
        )
        .sort((a, b) => a.action.name.localeCompare(b.action.name));
      return { access, all, matches };
    })
    .filter(({ matches }) => matches.length > 0);

  const toggle = (key: Key) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (!next.delete(key)) next.add(key);
      return next;
    });

  return (
    <div className="flex min-w-0 flex-col gap-4">
      {searchable && (
        <SearchInput
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          label={t('settings.tools.searchActions')}
        />
      )}
      {groups.length === 0 && (
        <EmptyState
          size="xs"
          illustration="none"
          title={t('settings.tools.noActionsMatch')}
        />
      )}
      {groups.map(({ access, all, matches }) => {
        const title = t(`settings.connectors.capabilityPlain.${access}`);
        const rows = (individual: boolean) => (
          <div className="flex flex-col gap-4">
            {matches.length < all.length && (
              <p className="text-muted-foreground text-xs" role="status">
                {t('settings.tools.filteredGroup', {
                  shown: formatCount(matches.length),
                  total: formatCount(all.length),
                })}
              </p>
            )}
            {matches.map(({ key, action }) => {
              const name = actionTitle(action.name);
              return (
                <ActionRow
                  key={key}
                  action={action}
                  rawName={typeof key === 'string' ? key : action.name}
                  open={expanded.has(key)}
                  onToggle={() => toggle(key)}
                  needsValue={needsValue?.(action) ?? false}
                  controls={
                    (individual || (canEdit && onDelete)) && (
                      <div className="flex flex-wrap items-center justify-between gap-2 pl-7 @lg:pl-0">
                        {individual && (
                          <PermissionSelect
                            value={permissionOf(action)}
                            disabled={!canEdit}
                            label={t('settings.connectors.permission.label', {
                              action: name,
                              interpolation: { escapeValue: false },
                            })}
                            onChange={(permission) =>
                              onPermission([key], permission)
                            }
                          />
                        )}
                        {canEdit && onDelete && (
                          <IconButton
                            label={t('settings.tools.deleteAction', {
                              name,
                              interpolation: { escapeValue: false },
                            })}
                            icon={ACTIONS.delete.icon}
                            variant="ghost-destructive-on-accent"
                            place="row"
                            onClick={() => onDelete(key)}
                          />
                        )}
                      </div>
                    )
                  }
                >
                  {children(action, key)}
                </ActionRow>
              );
            })}
          </div>
        );
        return (
          <PermissionGroup
            key={access}
            data-access={access}
            headingAs="h3"
            title={title}
            count={all.length}
            individualOnly={all.length === 1}
            groupLabel={t('settings.connectors.permission.groupLabel', {
              group: title,
            })}
            values={all.map(({ action }) => permissionOf(action))}
            disabled={!canEdit}
            onChoose={(permission) =>
              onPermission(
                all.map(({ key }) => key),
                permission,
              )
            }
          >
            {rows}
          </PermissionGroup>
        );
      })}
    </div>
  );
}
