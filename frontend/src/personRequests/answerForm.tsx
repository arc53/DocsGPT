import type { TFunction } from 'i18next';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import { FormField } from '@/components/ui/form-field';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Textarea } from '@/components/ui/textarea';

import type { RequestField } from './types';

/** Longest text a field keeps, and a long text field (`person_requests/state.py`). */
const TEXT_MAX_CHARS = 1000;
const LONG_TEXT_MAX_CHARS = 10000;
/** Longest comment kept with an answer. */
const COMMENT_MAX_CHARS = 4000;

/** A typed number: digits with one decimal comma or point; no exponent, hex, Infinity or NaN. */
const DECIMAL_RE = /^[+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)$/;
/** One comma before exactly three digits reads as a thousands separator as readily as a decimal comma. */
const COMMA_GROUP_RE = /^[+-]?[1-9]\d{0,2},\d{3}$/;
/** Digits in groups of three, with an optional decimal part: thousands separators. */
const GROUPED_RE = /^[+-]?[1-9]\d{0,2}(?:[.,]\d{3})+(?:[.,]\d+)?$/;

/**
 * Why a typed number can't go, by the rule the server parses it with
 * (`_number` in `person_requests/state.py`): a decimal comma or point is
 * fine, a thousands separator is refused rather than read as a smaller number.
 *
 * Args:
 *   value: What was typed.
 *
 * Returns:
 *   `null` when it is a number, `separator` when it has (or may have) a
 *   thousands separator, `invalid` otherwise.
 */
export function numberProblem(value: string): 'separator' | 'invalid' | null {
  const text = value.trim();
  if (!DECIMAL_RE.test(text))
    return GROUPED_RE.test(text) ? 'separator' : 'invalid';
  return COMMA_GROUP_RE.test(text) ? 'separator' : null;
}

const fieldDefault = (field: RequestField) =>
  field.default === null || field.default === undefined
    ? ''
    : String(field.default);

/** The fields a refused `bad_field_values` names: each server message starts with the field's label. */
const fieldsNamedIn = (fields: RequestField[], messages: string[]) =>
  fields
    .filter((field) =>
      messages.some((message) => message.startsWith(`${field.label} `)),
    )
    .map((field) => field.key);

/**
 * What a person fills in to answer a request: the author's fields (starting
 * from their rendered defaults) and a comment, with the fields marked when a
 * value can't go. The Activity panel and the chat card share it.
 *
 * Args:
 *   fields: The request's fields.
 */
export function useAnswerForm(fields: RequestField[]) {
  const [edited, setEdited] = useState<Record<string, string> | null>(null);
  const [comment, setComment] = useState('');
  const [invalid, setInvalid] = useState<Record<string, string>>({});
  const values =
    edited ??
    Object.fromEntries(fields.map((field) => [field.key, fieldDefault(field)]));

  return {
    /** Each field's value, its default until edited. */
    values,
    setValue: (key: string, value: string) =>
      setEdited({ ...values, [key]: value }),
    comment,
    setComment,
    /** A message per field key that can't go as it is. */
    invalid,
    /**
     * Marks number fields that aren't numbers.
     *
     * Returns:
     *   Whether the values can be sent.
     */
    check: (t: TFunction): boolean => {
      const problems: Record<string, string> = {};
      for (const field of fields) {
        const value = (values[field.key] ?? '').trim();
        const problem =
          field.type === 'number' && value ? numberProblem(value) : null;
        if (problem)
          problems[field.key] =
            problem === 'separator'
              ? t('personRequests.numberSeparator')
              : t('personRequests.numberInvalid');
      }
      setInvalid(problems);
      return Object.keys(problems).length === 0;
    },
    /** Marks the fields a `bad_field_values` refusal names. */
    markRefused: (t: TFunction, messages: string[]) =>
      setInvalid(
        Object.fromEntries(
          fieldsNamedIn(fields, messages).map((key) => [
            key,
            t('personRequests.fieldInvalid'),
          ]),
        ),
      ),
  };
}

export type AnswerForm = ReturnType<typeof useAnswerForm>;

/**
 * The author's fields and the comment, as floating-label fields stacked
 * `gap-5`.
 *
 * Args:
 *   form: `useAnswerForm`'s state.
 *   fields: The request's fields.
 *   labelSurface: The surface behind the fields (`background` in the panel,
 *     `muted` on the chat card).
 *   commentHint: Who reads the comment, when it is someone else.
 *   commentError: Why the comment can't go (too long).
 */
export function RequestFields({
  form,
  fields,
  labelSurface,
  commentHint,
  commentError,
}: {
  form: AnswerForm;
  fields: RequestField[];
  labelSurface: 'background' | 'muted' | 'card';
  commentHint?: string;
  commentError?: string;
}) {
  const { t } = useTranslation();
  const { values, setValue } = form;
  return (
    <div className="flex flex-col gap-5">
      {fields.map((field) => (
        <FormField
          key={field.key}
          labelSurface={labelSurface}
          label={field.label}
          error={form.invalid[field.key]}
        >
          {field.type === 'choice' ? (
            <Select
              value={values[field.key] || undefined}
              onValueChange={(value) => setValue(field.key, value)}
            >
              <SelectTrigger size="field" className="w-full">
                <SelectValue placeholder={t('personRequests.choose')} />
              </SelectTrigger>
              <SelectContent>
                {(field.options ?? []).map((option) => (
                  <SelectItem key={option} value={option}>
                    {option}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          ) : field.type === 'long_text' ? (
            <Textarea
              rows={3}
              maxLength={LONG_TEXT_MAX_CHARS}
              value={values[field.key] ?? ''}
              onChange={(e) => setValue(field.key, e.target.value)}
            />
          ) : (
            <Input
              type="text"
              inputMode={field.type === 'number' ? 'decimal' : undefined}
              maxLength={TEXT_MAX_CHARS}
              value={values[field.key] ?? ''}
              onChange={(e) => setValue(field.key, e.target.value)}
            />
          )}
        </FormField>
      ))}
      <FormField
        labelSurface={labelSurface}
        label={t('personRequests.comment')}
        hint={commentHint}
        error={commentError}
      >
        <Textarea
          rows={2}
          maxLength={COMMENT_MAX_CHARS}
          value={form.comment}
          onChange={(e) => form.setComment(e.target.value)}
        />
      </FormField>
    </div>
  );
}
