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

// The server's rule (`_number` in `person_requests/state.py`), mirrored to
// the character: Python's `\d` is any Unicode decimal digit (`\p{Nd}`), and
// `str.strip()` trims Python's whitespace, which isn't JS's `trim()`.

/** A typed number: digits with one decimal comma or point; no exponent, hex, Infinity or NaN. */
const DECIMAL_RE = /^[+-]?(?:\p{Nd}+(?:[.,]\p{Nd}+)?|[.,]\p{Nd}+)$/u;
/** One comma or point before exactly three digits reads as a thousands separator as readily as a decimal one. */
const ONE_GROUP_RE = /^[+-]?[1-9]\p{Nd}{0,2}[.,]\p{Nd}{3}$/u;
/** Digits in groups of three, with an optional decimal part: thousands separators. */
const GROUPED_RE = /^[+-]?[1-9]\p{Nd}{0,2}(?:[.,]\p{Nd}{3})+(?:[.,]\p{Nd}+)?$/u;
/** Python's whitespace (`str.isspace`): category Zs, or bidi class WS, B or S. */
const PY_SPACE = '[\\t\\n\\v\\f\\r\\x1c-\\x1f\\x85\\p{Zs}\\u2028\\u2029]';
const PY_STRIP_RE = new RegExp(`^${PY_SPACE}+|${PY_SPACE}+$`, 'gu');
const DIGIT_RE = /\p{Nd}/u;
const ANY_DIGIT_RE = /\p{Nd}/gu;

/** `str.strip()`: what the server trims before it reads a value. */
const pyStrip = (value: string) => value.replace(PY_STRIP_RE, '');

/**
 * The ASCII digit for any Unicode decimal digit, as Python's `float` reads
 * it: decimal digits come in runs of ten from 0, so the digit is its
 * distance from the start of its run of digits, mod 10.
 */
const asciiDigit = (digit: string): string => {
  const code = digit.codePointAt(0) ?? 0;
  if (code < 0x80) return digit;
  let start = code;
  while (start > 0 && DIGIT_RE.test(String.fromCodePoint(start - 1)))
    start -= 1;
  return String((code - start) % 10);
};

/** What a typed number is read as, or why it isn't one. */
export type NumberReading =
  { value: number } | { problem: 'separator' | 'invalid' };

/**
 * A typed number as the server reads it (`_number` in
 * `person_requests/state.py`): a decimal comma or point is fine, a thousands
 * separator is refused rather than read as a smaller number.
 *
 * Args:
 *   typed: What was typed.
 *
 * Returns:
 *   `{value}` (`-0` reads as `0`), or `{problem}`: `separator` when it has
 *   (or may have) a thousands separator, `invalid` otherwise (also a number
 *   too large to hold).
 */
export function readNumber(typed: string): NumberReading {
  // Any script's digits as ASCII first, so "١,٠٠٠" is a thousands separator too.
  const text = pyStrip(typed).replace(ANY_DIGIT_RE, asciiDigit);
  if (!DECIMAL_RE.test(text))
    return { problem: GROUPED_RE.test(text) ? 'separator' : 'invalid' };
  if (ONE_GROUP_RE.test(text)) return { problem: 'separator' };
  const value = Number(text.replace(',', '.'));
  if (!Number.isFinite(value)) return { problem: 'invalid' };
  return { value: value === 0 ? 0 : value };
}

/**
 * Why a typed number can't go, by {@link readNumber}.
 *
 * Args:
 *   value: What was typed.
 *
 * Returns:
 *   `null` when it is a number, else the problem.
 */
export function numberProblem(value: string): 'separator' | 'invalid' | null {
  const reading = readNumber(value);
  return 'problem' in reading ? reading.problem : null;
}

/**
 * What a typed number is read as, written for the person, when that isn't
 * what they typed ("1.0000" is 1, "1,5" is 1.5): a whole number in full, as
 * the server keeps it, a fraction with the language's decimal separator.
 *
 * Args:
 *   typed: What was typed.
 *   decimal: The language's decimal separator.
 *
 * Returns:
 *   The value as read, or `null` when it reads as typed, is blank, or isn't
 *   a number (the form refuses that instead).
 */
export function numberReadAs(typed: string, decimal: string): string | null {
  const text = pyStrip(typed);
  if (!text) return null;
  const reading = readNumber(text);
  if ('problem' in reading) return null;
  const shown = Number.isInteger(reading.value)
    ? BigInt(reading.value).toString()
    : String(reading.value).replace('.', decimal);
  return shown === text ? null : shown;
}

/** The decimal separator of a language, `.` when it can't be told. */
export const decimalSeparator = (language: string | undefined): string => {
  try {
    return (
      new Intl.NumberFormat(language)
        .formatToParts(1.5)
        .find((part) => part.type === 'decimal')?.value ?? '.'
    );
  } catch {
    return '.';
  }
};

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
        const value = pyStrip(values[field.key] ?? '');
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
  const { t, i18n } = useTranslation();
  const { values, setValue } = form;
  const decimal = decimalSeparator(i18n.language);
  /** What a number field's value is read as, when that isn't what was typed. */
  const readAs = (field: RequestField) => {
    const read =
      field.type === 'number'
        ? numberReadAs(values[field.key] ?? '', decimal)
        : null;
    return read === null
      ? undefined
      : t('personRequests.numberReadAs', { value: read });
  };
  return (
    <div className="flex flex-col gap-5">
      {fields.map((field) => (
        <FormField
          key={field.key}
          labelSurface={labelSurface}
          label={field.label}
          hint={readAs(field)}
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
