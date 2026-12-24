import { ACTIONS } from '@/components/ui/actions';
import { Check, Plus, X } from 'lucide-react';
import { useId, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '../components/ui/button';
import { IconButton } from '../components/ui/icon-button';
import { InlineMessage } from '../components/ui/inline-message';
import { Input } from '../components/ui/input';
import { SectionHeader } from '../components/ui/section-header';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableRow,
} from '../components/ui/table';
import { cn } from '../lib/utils';
import type { APIActionType, ParameterGroupType, UserToolType } from './types';

type Section = 'headers' | 'query_params' | 'body';
type Parameter = ParameterGroupType['properties'][string];
type BuiltInAction = UserToolType['actions'][number];
type BuiltInField = BuiltInAction['parameters']['properties'][string];
type Layout = 'headers' | 'properties' | 'builtin';

// Each layout has a different number of columns. Keep one set of controls
// and the column headers in the accessibility tree at every container width.
function ParameterTable({
  layout,
  title,
  columns,
  children,
}: {
  layout: Layout;
  title: string;
  columns: string[];
  children: ReactNode;
}) {
  return (
    <TableContainer className="@container">
      <Table
        aria-label={title}
        role="table"
        minWidth="min-w-0"
        className={cn(
          'table-fixed wrap-anywhere',
          layout === 'headers' &&
            '@max-2xl:block @max-2xl:[&_tbody]:block @max-2xl:[&_td]:w-auto @max-2xl:[&_td]:max-w-none @max-2xl:[&_td]:min-w-0 @max-2xl:[&_thead]:sr-only @max-2xl:[&_tr]:grid',
          layout === 'builtin' &&
            '@max-3xl:block @max-3xl:[&_tbody]:block @max-3xl:[&_td]:w-auto @max-3xl:[&_td]:max-w-none @max-3xl:[&_td]:min-w-0 @max-3xl:[&_thead]:sr-only @max-3xl:[&_tr]:grid',
          layout === 'properties' &&
            '@max-4xl:block @max-4xl:[&_tbody]:block @max-4xl:[&_td]:w-auto @max-4xl:[&_td]:max-w-none @max-4xl:[&_td]:min-w-0 @max-4xl:[&_thead]:sr-only @max-4xl:[&_tr]:grid',
        )}
      >
        <TableHead role="rowgroup">
          <TableRow role="row">
            {columns.map((label, i) => (
              <TableHeader
                key={label}
                role="columnheader"
                scope="col"
                width={
                  i === 0
                    ? '14rem'
                    : i === 2 && layout !== 'headers'
                      ? '11rem'
                      : undefined
                }
              >
                {label}
              </TableHeader>
            ))}
            {layout !== 'builtin' && (
              <TableHeader
                role="columnheader"
                scope="col"
                width="40px"
                align="center"
              />
            )}
          </TableRow>
        </TableHead>
        <TableBody role="rowgroup">{children}</TableBody>
      </Table>
    </TableContainer>
  );
}

function FieldCell({
  layout,
  label,
  children,
}: {
  layout: Layout;
  label: string;
  children: ReactNode;
}) {
  return (
    <TableCell role="cell">
      <span
        aria-hidden
        className={cn(
          'text-muted-foreground mb-1 block text-xs',
          layout === 'headers' && '@2xl:hidden',
          layout === 'builtin' && '@3xl:hidden',
          layout === 'properties' && '@4xl:hidden',
        )}
      >
        {label}
      </span>
      {children}
    </TableCell>
  );
}

function FilledBySelect({
  label,
  value,
  disabled,
  onChange,
}: {
  label: string;
  value: boolean;
  disabled: boolean;
  onChange: (value: boolean) => void;
}) {
  const { t } = useTranslation();
  return (
    <Select
      value={value ? 'ai' : 'fixed'}
      disabled={disabled}
      onValueChange={(v) => onChange(v === 'ai')}
    >
      <SelectTrigger size="sm" className="w-full" aria-label={label}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="ai">
          {t('settings.connectors.parameters.ai')}
        </SelectItem>
        <SelectItem value="fixed">
          {t('settings.connectors.parameters.fixed')}
        </SelectItem>
      </SelectContent>
    </Select>
  );
}

function TypeSelect({
  label,
  value,
  body,
  onChange,
}: {
  label: string;
  value: Parameter['type'];
  body: boolean;
  onChange: (value: Parameter['type']) => void;
}) {
  const { t } = useTranslation();
  return (
    <Select
      value={value}
      onValueChange={(v) => onChange(v as Parameter['type'])}
    >
      <SelectTrigger size="sm" className="w-full" aria-label={label}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {[
          'string',
          'integer',
          'number',
          'boolean',
          ...(body ? ['array', 'object'] : []),
        ].map((kind) => (
          <SelectItem key={kind} value={kind}>
            {t(`settings.tools.parameterTypes.${kind}`)}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

const interpolation = { escapeValue: false };

function valueText(value: Parameter['value']) {
  return value != null && typeof value === 'object'
    ? JSON.stringify(value)
    : String(value ?? '');
}

// Compare decimal digits and scale without rounding the input through Number.
// For example, 1.20e1 and 12 are the same value, but 1.0000000000000001 and 1 are not.
function decimalParts(text: string) {
  const [mantissa, exponent = '0'] = text.split(/e/i);
  const [whole, fraction = ''] = mantissa.replace(/^-/, '').split('.');
  const digits = (whole + fraction).replace(/^0+/, '');
  if (!digits) return '0';
  const scale = Number(exponent) - fraction.length + digits.length;
  return digits.replace(/0+$/, '') + 'e' + scale;
}

function checkNumber(
  _key: string,
  value: unknown,
  context?: { source?: string },
) {
  if (
    typeof value === 'number' &&
    (!Number.isFinite(value) ||
      (Number.isInteger(value) && !Number.isSafeInteger(value)) ||
      (context?.source &&
        decimalParts(context.source) !== decimalParts(String(value))))
  )
    throw new RangeError('Number cannot round-trip through JSON');
  return value;
}

/** Validate the editor text without replacing it while the user types. Empty means unset, including for optional fields. */
export function bodyValue({
  type,
  value,
}: Parameter): Parameter['value'] | undefined {
  if (
    value == null ||
    value === '' ||
    !['integer', 'boolean', 'number', 'array', 'object'].includes(type)
  )
    return value ?? '';
  try {
    // The reviver also sees every number inside arrays and objects.
    const parsed = JSON.parse(
      typeof value === 'string' ? value : JSON.stringify(value),
      checkNumber,
    );
    if (type === 'integer')
      return Number.isSafeInteger(parsed) ? parsed : undefined;
    if (type === 'array') return Array.isArray(parsed) ? parsed : undefined;
    if (type === 'object')
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
        ? parsed
        : undefined;
    if (type === 'number') return Number.isFinite(parsed) ? parsed : undefined;
    return typeof parsed === 'boolean' ? parsed : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Whether an action has a fixed, required header or query value that nobody
 * has filled in. Import Spec adds a spec's credentials this way, marked
 * `spec_required`: the "Filled by" switch sets `required` to who fills the
 * field, so after AI and back to Fixed only the marker remembers the spec
 * needs it. The request would go out without the value. A saved value comes
 * back masked, with `has_value`.
 */
export function needsValue(action: APIActionType): boolean {
  return (['headers', 'query_params'] as const).some((section) =>
    Object.values(action[section]?.properties ?? {}).some(
      (param) =>
        (param.required === true || param.spec_required === true) &&
        !param.filled_by_llm &&
        !param.has_value &&
        String(param.value ?? '').trim() === '',
    ),
  );
}

export function BuiltInParameters({
  action,
  canFixValues,
  onChange,
}: {
  action: BuiltInAction;
  canFixValues: boolean;
  onChange: (key: string, patch: Partial<BuiltInField>) => void;
}) {
  const { t } = useTranslation();
  const fields = Object.entries(action.parameters?.properties ?? {});
  if (!fields.length) return null;
  const title = t('settings.tools.parameters');
  const columns = [
    t('settings.tools.fieldName'),
    t('settings.tools.fieldType'),
    t('settings.tools.filledBy'),
    t('settings.tools.fieldDescription'),
    t('settings.tools.value'),
  ];
  return (
    <ParameterTable layout="builtin" title={title} columns={columns}>
      {fields.map(([name, field]) => {
        const label = (index: number) =>
          t('settings.tools.parameterField', {
            section: title,
            field: columns[index],
            name,
            interpolation,
          });
        return (
          <TableRow key={name} role="row">
            <FieldCell layout="builtin" label={columns[0]}>
              {name}
            </FieldCell>
            <FieldCell layout="builtin" label={columns[1]}>
              {field.type === 'string' || field.type === 'integer'
                ? t(`settings.tools.parameterTypes.${field.type}`)
                : field.type}
            </FieldCell>
            <FieldCell layout="builtin" label={columns[2]}>
              <FilledBySelect
                label={label(2)}
                value={field.filled_by_llm}
                disabled={!canFixValues}
                onChange={(filled) =>
                  onChange(name, { filled_by_llm: filled, required: filled })
                }
              />
            </FieldCell>
            <FieldCell layout="builtin" label={columns[3]}>
              <Input
                size="sm"
                aria-label={label(3)}
                value={field.description}
                onChange={(e) =>
                  onChange(name, { description: e.target.value })
                }
              />
            </FieldCell>
            <FieldCell layout="builtin" label={columns[4]}>
              <Input
                size="sm"
                aria-label={label(4)}
                value={field.value ?? ''}
                disabled={field.filled_by_llm || !canFixValues}
                onChange={(e) => onChange(name, { value: e.target.value })}
              />
            </FieldCell>
          </TableRow>
        );
      })}
    </ParameterTable>
  );
}

type Edit = { original?: string; name: string; type: Parameter['type'] };

/** Edits apply to the latest action, including consecutive changes in the same render. */
export function ApiParameters({
  action,
  section,
  canEdit,
  canEditCredentials,
  canFixValues,
  onChange,
}: {
  action: APIActionType;
  section: Section;
  canEdit: boolean;
  canEditCredentials: boolean;
  canFixValues: boolean;
  onChange: (update: (action: APIActionType) => APIActionType) => void;
}) {
  const { t } = useTranslation();
  const [edit, setEdit] = useState<Edit | null>(null);
  const errorId = useId();
  const title = t(
    `settings.tools.${section === 'query_params' ? 'queryParameters' : section}`,
  );
  const headers = section === 'headers';
  const layout = headers ? 'headers' : 'properties';
  const properties = action[section].properties;
  const fields = Object.entries(properties);
  const name = edit?.name.trim() ?? '';
  const duplicate =
    name && name !== edit?.original && Object.hasOwn(properties, name);
  const columns = {
    name: t('settings.tools.name'),
    type: t('settings.tools.type'),
    filled: t('settings.tools.filledBy'),
    description: t('settings.tools.description'),
    value: t('settings.tools.value'),
  };
  const labels = headers
    ? [columns.name, columns.value, columns.description]
    : Object.values(columns);
  type Properties = ParameterGroupType['properties'];
  const update = (apply: (fields: Properties) => Properties) => {
    onChange((prev) => {
      const group = prev[section];
      const properties = apply(group.properties);
      // An object's own required list is reserved for its children. Track
      // its outer name across renames, removal and changes of "Filled by".
      const required = Object.keys(properties).filter((name) =>
        Array.isArray(properties[name].required)
          ? properties[name].filled_by_llm
          : group.required?.includes(name),
      );
      return {
        ...prev,
        [section]: {
          ...group,
          properties,
          ...(group.required || required.length ? { required } : {}),
        },
      };
    });
  };
  const change = (key: string, patch: Partial<Parameter>) =>
    update((fields) => ({ ...fields, [key]: { ...fields[key], ...patch } }));
  const changeType = (key: string, type: Parameter['type']) =>
    update((fields) => {
      if (fields[key].type === type) return fields;
      const next = { ...fields[key], type };
      delete next.items;
      delete next.properties;
      delete next.additionalProperties;
      if (type === 'array') next.items = {};
      if (Array.isArray(next.required)) next.required = next.filled_by_llm;
      if (canFixValues && section === 'body') {
        if (type !== 'integer' || !Number.isInteger(next.value))
          next.value = valueText(next.value);
        // The default is disabled while the model fills the field. Discard
        // only defaults that cannot be submitted with the new type.
        if (next.filled_by_llm && bodyValue(next) === undefined)
          next.value = '';
      }
      return { ...fields, [key]: next };
    });
  const submit = () => {
    if (!edit || !name || duplicate || name === edit.original) return;
    const { original, type } = edit;
    update((fields) => {
      if (original === undefined) {
        return {
          ...fields,
          [name]: {
            type,
            ...(type === 'array' ? { items: {} } : {}),
            description: '',
            value: '',
            filled_by_llm: false,
            required: false,
          },
        };
      }
      const { [original]: value, ...rest } = fields;
      if (section !== 'body' && value.has_value) {
        // Even after several edits the server knows only the saved name.
        const { renamed_from = original, ...spec } = value;
        return {
          ...rest,
          [name]: name === renamed_from ? spec : { ...spec, renamed_from },
        };
      }
      return { ...rest, [name]: value };
    });
    setEdit(null);
  };
  const keyInput = edit && (
    <Input
      autoFocus
      size="sm"
      className="min-w-0 flex-1"
      placeholder={
        edit.original === undefined
          ? t('settings.tools.propertyName')
          : undefined
      }
      aria-label={
        edit.original === undefined
          ? t('settings.tools.addParameter', { section: title })
          : t('settings.tools.renameParameter', {
              section: title,
              name: edit.original,
              interpolation,
            })
      }
      aria-invalid={duplicate ? true : undefined}
      aria-describedby={duplicate ? errorId : undefined}
      value={edit.name}
      onChange={(e) => setEdit({ ...edit, name: e.target.value })}
      onKeyDown={(e) => {
        if (e.nativeEvent.isComposing) return;
        if (e.key === 'Enter') {
          e.preventDefault();
          submit();
        }
        if (e.key === 'Escape') {
          e.preventDefault();
          setEdit(null);
        }
      }}
    />
  );
  const error = duplicate ? (
    <InlineMessage level="danger" id={errorId}>
      {t('settings.tools.parameterAlreadyExists')}
    </InlineMessage>
  ) : null;
  return (
    <div className="flex min-w-0 flex-col gap-3">
      <SectionHeader
        as="h4"
        size="xs"
        title={title}
        actions={
          canEdit &&
          !edit && (
            <Button
              variant="outline"
              type="button"
              place="row"
              aria-label={t('settings.tools.addParameter', { section: title })}
              onClick={() => setEdit({ name: '', type: 'string' })}
            >
              <Plus aria-hidden />
              {t('settings.tools.add')}
            </Button>
          )
        }
      />
      {fields.length > 0 && (
        <ParameterTable title={title} layout={layout} columns={labels}>
          {fields.map(([key, param]) => {
            const details = { section: title, name: key, interpolation };
            const label = (field: string) =>
              t('settings.tools.parameterField', { ...details, field });
            const editableKey =
              canEdit &&
              (canFixValues ||
                (!param.has_value &&
                  (param.value === '' || param.value == null)));
            const secret = section !== 'body' && param.has_value;
            const invalid =
              section === 'body' &&
              canFixValues &&
              bodyValue(param) === undefined;
            const value = (
              <FieldCell layout={layout} label={columns.value}>
                <Input
                  size="sm"
                  aria-label={label(columns.value)}
                  aria-invalid={invalid || undefined}
                  type={secret ? 'password' : 'text'}
                  placeholder={
                    secret
                      ? t('settings.tools.savedSecretPlaceholder')
                      : headers
                        ? t('settings.tools.headerValuePlaceholder')
                        : undefined
                  }
                  disabled={
                    !canFixValues ||
                    (!headers && param.filled_by_llm) ||
                    (section !== 'body' && !canEditCredentials)
                  }
                  value={valueText(param.value)}
                  onChange={(e) => change(key, { value: e.target.value })}
                />
                {invalid && (
                  <InlineMessage level="danger">
                    {t('settings.tools.parameterValueInvalid', {
                      name: key,
                      type: t(`settings.tools.parameterTypes.${param.type}`),
                      interpolation,
                    })}
                  </InlineMessage>
                )}
              </FieldCell>
            );
            return (
              <TableRow key={key} role="row">
                <FieldCell layout={layout} label={columns.name}>
                  {edit?.original === key ? (
                    <>
                      <div className="flex items-center gap-2">
                        {keyInput}
                        <div className="flex shrink-0 gap-1">
                          <IconButton
                            label={t('settings.tools.save')}
                            variant="ghost-muted"
                            place="row"
                            icon={Check}
                            onClick={submit}
                          />
                          <IconButton
                            label={t('settings.tools.cancel')}
                            variant="ghost-muted"
                            place="row"
                            icon={X}
                            onClick={() => setEdit(null)}
                          />
                        </div>
                      </div>
                      {error}
                    </>
                  ) : (
                    <div className="flex items-center justify-between gap-2">
                      <span className="min-w-0 wrap-anywhere">{key}</span>
                      {editableKey && (
                        <IconButton
                          label={t('settings.tools.renameParameter', details)}
                          icon={ACTIONS.edit.icon}
                          variant="ghost-muted"
                          place="row"
                          onClick={() =>
                            setEdit({
                              original: key,
                              name: key,
                              type: param.type,
                            })
                          }
                        />
                      )}
                    </div>
                  )}
                </FieldCell>
                {headers ? (
                  value
                ) : (
                  <>
                    <FieldCell layout={layout} label={columns.type}>
                      <TypeSelect
                        label={label(columns.type)}
                        body={section === 'body'}
                        value={param.type}
                        onChange={(type) => changeType(key, type)}
                      />
                    </FieldCell>
                    <FieldCell layout={layout} label={columns.filled}>
                      <FilledBySelect
                        label={label(columns.filled)}
                        value={param.filled_by_llm}
                        disabled={!canFixValues}
                        onChange={(filled) =>
                          change(key, {
                            filled_by_llm: filled,
                            required: Array.isArray(param.required)
                              ? param.required
                              : filled,
                          })
                        }
                      />
                    </FieldCell>
                  </>
                )}
                <FieldCell layout={layout} label={columns.description}>
                  <Input
                    aria-label={label(columns.description)}
                    value={param.description}
                    size="sm"
                    onChange={(e) =>
                      change(key, { description: e.target.value })
                    }
                  />
                </FieldCell>
                {!headers && value}
                <TableCell width="40px" role="cell" align="center">
                  {editableKey && (
                    <div className="flex justify-center">
                      <IconButton
                        label={t('settings.tools.removeParameter', details)}
                        icon={ACTIONS.remove.icon}
                        variant="ghost-destructive"
                        place="row"
                        onClick={() => {
                          update((fields) => {
                            const next = { ...fields };
                            delete next[key];
                            return next;
                          });
                          if (edit?.original === key) setEdit(null);
                        }}
                      />
                    </div>
                  )}
                </TableCell>
              </TableRow>
            );
          })}
        </ParameterTable>
      )}
      {edit && edit.original === undefined && (
        <div className="flex flex-wrap items-start gap-2">
          <div className="min-w-0 grow basis-48">
            {keyInput}
            {error}
          </div>
          {!headers && (
            <div className="min-w-0 basis-36">
              <TypeSelect
                body={section === 'body'}
                label={t('settings.tools.parameterField', {
                  section: title,
                  field: columns.type,
                  name: edit.name,
                  interpolation,
                })}
                value={edit.type}
                onChange={(type) => setEdit({ ...edit, type })}
              />
            </div>
          )}
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              variant="ghost"
              place="row"
              onClick={() => setEdit(null)}
            >
              {t('settings.tools.cancel')}
            </Button>
            <Button type="button" place="row" onClick={submit}>
              {t('settings.tools.add')}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
