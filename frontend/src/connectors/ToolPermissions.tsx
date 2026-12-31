import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import connectorsService from '../api/services/connectorsService';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Collapsible, CollapsibleTrigger } from '../components/ui/collapsible';
import { Badge } from '../components/ui/badge';
import { Card } from '../components/ui/card';
import { SectionHeader } from '../components/ui/section-header';
import { StatusTag } from '../components/ui/status-mark';
import { showActionToast } from '../notifications/actionToastSlice';
import { selectToken } from '../preferences/preferenceSlice';
import { formatCount } from '../utils/dateTimeUtils';
import ActionParameters, {
  ActionParametersToggle,
  type ParameterValue,
} from './ActionParameters';
import {
  connectionErrorCode,
  connectionErrorMessage,
} from './connectionErrors';
import { actionTitle } from './i18n';
import { InjectionFlagBadge, injectionFlagged } from './injectionWarning';
import PermissionGroup, {
  PermissionRow,
  PermissionSelect,
} from './PermissionGroup';
import type {
  ActionPermission,
  ConnectionTool,
  ConnectionToolAction,
} from './types';

/**
 * One action under Customize: its name, what it does and its permission,
 * with its parameters one click away and a count of the values fixed there.
 */
function ActionRow({
  action,
  onPermission,
  onParameters,
}: {
  action: ConnectionToolAction;
  onPermission: (permission: ActionPermission) => void;
  onParameters: (changes: Record<string, ParameterValue>) => Promise<boolean>;
}) {
  const { t } = useTranslation();
  const [showParameters, setShowParameters] = useState(false);
  const parametersId = useId();
  const parameters = action.parameters ?? [];
  const flagged = injectionFlagged(action);
  const fixedCount = parameters.filter((parameter) => parameter.fixed).length;
  const title = actionTitle(action.name);
  return (
    <PermissionRow
      title={title}
      name={action.name}
      description={action.description}
      badge={
        (flagged || fixedCount > 0) && (
          <>
            {flagged && <InjectionFlagBadge />}
            {fixedCount > 0 && (
              <Badge variant="neutral">
                {t('settings.connectors.parameters.fixedCount', {
                  count: fixedCount,
                  formatted: formatCount(fixedCount),
                })}
              </Badge>
            )}
          </>
        )
      }
      control={
        <PermissionSelect
          value={action.permission}
          onChange={onPermission}
          label={t('settings.connectors.permission.label', { action: title })}
        />
      }
      after={
        parameters.length > 0 && (
          // The row's gap-3 would open a gap under a closed list, so the
          // list pulls it back and carries it inside, where it folds away.
          <Collapsible
            open={showParameters}
            id={parametersId}
            className="-mt-3"
          >
            <div className="pt-3">
              <ActionParameters parameters={parameters} onSave={onParameters} />
            </div>
          </Collapsible>
        )
      }
    >
      {parameters.length > 0 && (
        <ActionParametersToggle
          action={title}
          open={showParameters}
          onToggle={() => setShowParameters(!showParameters)}
          controls={parametersId}
        />
      )}
    </PermissionRow>
  );
}

type GroupHeading = 'h4' | 'h5' | 'h6';
type PermissionChanges = Record<string, ActionPermission>;

/** Inspect a non-empty permission group without mounting editable controls or parameters. */
function ReadOnlyGroup({
  title,
  toolName,
  headingAs,
  actions,
}: {
  title: string;
  toolName: string;
  headingAs: GroupHeading;
  actions: Pick<
    ConnectionToolAction,
    'name' | 'access' | 'description' | 'injection' | 'permission'
  >[];
}) {
  const { t } = useTranslation();
  const id = useId();
  const first = actions[0];
  const mixed = actions.some(
    (action) => action.permission !== first.permission,
  );
  const [open, setOpen] = useState(mixed);
  useEffect(() => {
    if (mixed) setOpen(true);
  }, [mixed]);

  return (
    <div data-access={first.access} className="flex flex-col gap-3">
      <SectionHeader
        as={headingAs}
        size="xs"
        title={title}
        count={actions.length}
        actions={
          !mixed && (
            <span className="text-muted-foreground text-xs">
              {t(`settings.connectors.permission.summary.${first.permission}`)}
            </span>
          )
        }
      />
      <div>
        <CollapsibleTrigger
          open={open}
          onOpenChange={setOpen}
          controls={id}
          aria-label={t('settings.connectors.permission.viewActionsFor', {
            group: title,
            tool: toolName,
            interpolation: { escapeValue: false },
          })}
        >
          {t('settings.connectors.permission.viewActions')}
        </CollapsibleTrigger>
        <Collapsible open={open} id={id}>
          <ul className="flex flex-col gap-3 pt-3">
            {actions.map((action) => (
              <li
                key={action.name}
                className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-x-3"
              >
                <p
                  title={action.name}
                  className="text-foreground text-sm wrap-anywhere"
                >
                  {actionTitle(action.name)}
                </p>
                {mixed && (
                  <span className="text-muted-foreground text-xs">
                    {t(`settings.connectors.permission.${action.permission}`)}
                  </span>
                )}
                {injectionFlagged(action) && (
                  <StatusTag
                    className="col-span-full"
                    level="warning"
                    label={t('settings.connectors.injection.flagged')}
                  />
                )}
                {action.description && (
                  <p className="text-muted-foreground col-span-full text-xs wrap-anywhere">
                    {action.description}
                  </p>
                )}
              </li>
            ))}
          </ul>
        </Collapsible>
      </div>
    </div>
  );
}

/**
 * One tool's actions in two groups, what it looks up and what it does, each
 * set at once to Allow / Ask first / Off, or to Customize, which lists the
 * actions with their own choice and opens their parameters to fix values the
 * AI must always use. Permission changes save immediately and roll back on
 * failure. Only editors see parameters and `children` (a tool-wide switch).
 */
export default function ToolPermissions({
  connectionId,
  tool,
  onChange,
  readOnly = false,
  variant = 'outline',
  groupHeadingAs = 'h4',
  children,
}: {
  connectionId: string;
  tool: ConnectionTool;
  onChange?: (tool: ConnectionTool) => void;
  readOnly?: boolean;
  /** The panel surface: `outline` in a modal, `subtle` in the drawer. */
  variant?: 'outline' | 'subtle';
  /** The groups' heading level, one below the surface's own headings. */
  groupHeadingAs?: GroupHeading;
  children?: ReactNode;
}) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const [confirmed, setConfirmed] = useState(tool.actions);
  const [pending, setPending] = useState<PermissionChanges[]>([]);
  const running = useRef<Promise<unknown>>(Promise.resolve());
  useEffect(() => setConfirmed(tool.actions), [tool.actions]);

  // Only pending choices override the last server snapshot. Removing a
  // refused change leaves both earlier confirmations and later edits intact.
  const permissions = new Map(pending.flatMap((edit) => Object.entries(edit)));
  const actions = readOnly
    ? tool.actions
    : confirmed.map((action) => {
        const permission = permissions.get(action.name);
        return permission ? { ...action, permission } : action;
      });

  // Both endpoints write the whole actions array. Serialize them per tool,
  // sending each edit as requested even if another save fails first.
  const save = (
    request: () => Promise<{ success: boolean; tool?: ConnectionTool }>,
    changes?: PermissionChanges,
  ) => {
    if (changes) setPending((queue) => [...queue, changes]);
    const result = running.current
      .then(request)
      .catch(() => null)
      .then((data) => {
        if (changes) setPending((queue) => queue.slice(1));
        if (data?.success && data.tool) {
          setConfirmed(data.tool.actions);
          onChange?.(data.tool);
          return true;
        }
        dispatch(
          showActionToast({
            variant: 'destructive',
            message: connectionErrorCode(data)
              ? connectionErrorMessage(t, data)
              : changes
                ? t('settings.connectors.permission.saveFailed')
                : t('settings.connectors.parameters.saveFailed'),
          }),
        );
        return false;
      });
    running.current = result;
    return result;
  };

  const setPermissions = (changes: PermissionChanges) =>
    save(
      () =>
        connectorsService.setToolPermissions(
          connectionId,
          tool.id,
          changes,
          token,
        ),
      changes,
    );

  const setParameters = (
    actionName: string,
    changes: Record<string, ParameterValue>,
  ) =>
    save(() =>
      connectorsService.setToolParameters(
        connectionId,
        tool.id,
        actionName,
        changes,
        token,
      ),
    );

  const groups = (['read', 'write'] as const)
    .map((access) => ({
      access,
      actions: actions.filter((action) => action.access === access),
    }))
    .filter((group) => group.actions.length > 0);
  // A warning names how many descriptions were flagged without changing permissions.
  const flagged = actions.filter(injectionFlagged).length;

  return (
    <Card variant={variant} padding="sm" className="gap-4">
      {!readOnly && children}
      {flagged > 0 && (
        <Alert variant="warning" data-testid="tool-injection-warning">
          <AlertDescription>
            {t(
              readOnly
                ? 'settings.connectors.injection.readOnlyNotice'
                : 'settings.connectors.injection.notice',
              {
                count: flagged,
                formatted: formatCount(flagged),
              },
            )}
          </AlertDescription>
        </Alert>
      )}
      {groups.map((group) => {
        const name = t(`settings.connectors.capabilityPlain.${group.access}`);
        if (readOnly) {
          return (
            <ReadOnlyGroup
              key={group.access}
              headingAs={groupHeadingAs}
              title={name}
              toolName={tool.display_name}
              actions={group.actions}
            />
          );
        }
        return (
          <PermissionGroup
            key={group.access}
            data-access={group.access}
            headingAs={groupHeadingAs}
            title={name}
            count={group.actions.length}
            values={group.actions.map((action) => action.permission)}
            groupLabel={t('settings.connectors.permission.groupLabel', {
              group: name,
            })}
            onChoose={(permission) =>
              setPermissions(
                Object.fromEntries(
                  group.actions.map((action) => [action.name, permission]),
                ),
              )
            }
          >
            {(customizing) =>
              customizing && (
                <ul className="flex flex-col gap-3">
                  {group.actions.map((action) => (
                    <ActionRow
                      key={action.name}
                      action={action}
                      onPermission={(permission) =>
                        setPermissions({ [action.name]: permission })
                      }
                      onParameters={(changes) =>
                        setParameters(action.name, changes)
                      }
                    />
                  ))}
                </ul>
              )
            }
          </PermissionGroup>
        );
      })}
    </Card>
  );
}
