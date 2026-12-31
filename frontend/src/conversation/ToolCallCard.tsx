import type { HTMLAttributes, ReactNode } from 'react';

import { cn } from '@/lib/utils';

/**
 * The frame every in-chat card for a paused tool call shares (the approval
 * card and the Connect card): a header row with the connector's logo, a
 * readable title ("GitHub · Create issue") and a status, then an
 * optional body and the actions row. It never grows past the chat column:
 * the title truncates, the body wraps and the actions wrap.
 *
 * The request card of an Ask a Person step shares it too: a 32px tile in
 * `leading`, and the `subtle` surface when it only says who is asked.
 *
 * @param icon - The connector logo (or the tool's icon), 20px.
 * @param leading - A 32px tile in place of `icon`.
 * @param surface - `muted` (the default): a card that asks for something;
 *   `subtle`: a quiet one on the page background.
 * @param title - The call's name, one line.
 * @param meta - A muted one-line extra after the title (an arguments preview).
 * @param state - The state of the call.
 * @param wrapHeader - Allow the status to wrap so a duration remains readable.
 * @param children - The body: a sentence, the arguments well.
 * @param actions - The actions row, omitted when empty.
 */
export default function ToolCallCard({
  icon,
  leading,
  wrapHeader = false,
  surface = 'muted',
  title,
  meta,
  state,
  children,
  actions,
  className,
  ...rest
}: {
  icon?: ReactNode;
  leading?: ReactNode;
  wrapHeader?: boolean;
  surface?: 'muted' | 'subtle';
  title: ReactNode;
  meta?: ReactNode;
  state?: ReactNode;
  children?: ReactNode;
  actions: ReactNode;
  className?: string;
} & Omit<HTMLAttributes<HTMLDivElement>, 'title'>) {
  return (
    <div
      className={cn(
        'border-border mb-2 flex w-full min-w-0 flex-col gap-2 overflow-hidden rounded-2xl border px-4 py-3',
        surface === 'subtle' ? 'bg-background' : 'bg-muted',
        className,
      )}
      {...rest}
    >
      <div
        className={cn(
          'flex min-w-0 items-center gap-2',
          wrapHeader && 'flex-wrap',
        )}
      >
        {leading ??
          (icon && (
            <span className="flex size-5 shrink-0 items-center justify-center">
              {icon}
            </span>
          ))}
        <span
          className="min-w-0 truncate text-sm font-medium"
          title={typeof title === 'string' ? title : undefined}
        >
          {title}
        </span>
        {/* No meta, no empty span: it would cost the title a gap. The state
            keeps to the end with `ml-auto`. */}
        {meta ? (
          <span className={wrapHeader ? 'shrink-0' : 'min-w-0 flex-1'}>
            {meta}
          </span>
        ) : null}
        {state && (
          <span className="ml-auto flex max-w-full shrink-0">{state}</span>
        )}
      </div>
      {children && (
        <div className="min-w-0 text-sm wrap-break-word">{children}</div>
      )}
      {actions && (
        <div className="flex flex-wrap items-center gap-2">{actions}</div>
      )}
    </div>
  );
}
