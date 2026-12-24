import * as React from 'react';
import {
  CheckIcon,
  ChevronRightIcon,
  CircleIcon,
  EllipsisVertical,
  type LucideIcon,
} from 'lucide-react';
import { DropdownMenu as DropdownMenuPrimitive } from 'radix-ui';

import { cn } from '@/lib/utils';
import { Button } from '@/components/ui/button';
import { Tooltip, TooltipContent, TooltipTrigger } from './tooltip';

function DropdownMenu({
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Root>) {
  return <DropdownMenuPrimitive.Root data-slot="dropdown-menu" {...props} />;
}

function DropdownMenuPortal({
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Portal>) {
  return (
    <DropdownMenuPrimitive.Portal data-slot="dropdown-menu-portal" {...props} />
  );
}

function DropdownMenuTrigger({
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Trigger>) {
  return (
    <DropdownMenuPrimitive.Trigger
      data-slot="dropdown-menu-trigger"
      {...props}
    />
  );
}

function DropdownMenuContent({
  className,
  sideOffset = 4,
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Content>) {
  return (
    <DropdownMenuPrimitive.Portal>
      <DropdownMenuPrimitive.Content
        data-slot="dropdown-menu-content"
        sideOffset={sideOffset}
        className={cn(
          'bg-popover text-popover-foreground data-[side=bottom]:slide-in-from-top-2 data-[side=left]:slide-in-from-right-2 data-[side=right]:slide-in-from-left-2 data-[side=top]:slide-in-from-bottom-2 data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-95 data-[state=open]:animate-in data-[state=open]:fade-in-0 data-[state=open]:zoom-in-95 z-200 max-h-(--radix-dropdown-menu-content-available-height) min-w-32 origin-(--radix-dropdown-menu-content-transform-origin) overflow-x-hidden overflow-y-auto rounded-xl border p-1 shadow-md',
          className,
        )}
        {...props}
      />
    </DropdownMenuPrimitive.Portal>
  );
}

function DropdownMenuGroup({
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Group>) {
  return (
    <DropdownMenuPrimitive.Group data-slot="dropdown-menu-group" {...props} />
  );
}

function DropdownMenuItem({
  className,
  inset,
  variant = 'default',
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Item> & {
  inset?: boolean;
  variant?: 'default' | 'destructive';
}) {
  return (
    <DropdownMenuPrimitive.Item
      data-slot="dropdown-menu-item"
      data-inset={inset}
      data-variant={variant}
      className={cn(
        "focus:bg-accent focus:text-accent-foreground data-[variant=destructive]:text-destructive-text data-[variant=destructive]:focus:bg-destructive/5 data-[variant=destructive]:focus:text-destructive-text dark:data-[variant=destructive]:focus:bg-destructive/15 [&_svg:not([class*='text-'])]:text-muted-foreground data-[variant=destructive]:*:[svg]:text-destructive-text! relative flex cursor-default items-center gap-2 rounded-sm px-2 py-1.5 text-sm outline-hidden select-none data-[disabled]:pointer-events-none data-[disabled]:opacity-50 data-[inset]:pl-8 [&_svg]:pointer-events-none [&_svg]:shrink-0 [&_svg:not([class*='size-'])]:size-4",
        className,
      )}
      {...props}
    />
  );
}

function DropdownMenuCheckboxItem({
  className,
  children,
  checked,
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.CheckboxItem>) {
  return (
    <DropdownMenuPrimitive.CheckboxItem
      data-slot="dropdown-menu-checkbox-item"
      className={cn(
        "focus:bg-accent focus:text-accent-foreground relative flex cursor-default items-center gap-2 rounded-sm py-1.5 pr-2 pl-8 text-sm outline-hidden select-none data-[disabled]:pointer-events-none data-[disabled]:opacity-50 [&_svg]:pointer-events-none [&_svg]:shrink-0 [&_svg:not([class*='size-'])]:size-4",
        className,
      )}
      checked={checked}
      {...props}
    >
      <span className="pointer-events-none absolute left-2 flex size-3.5 items-center justify-center">
        <DropdownMenuPrimitive.ItemIndicator>
          <CheckIcon className="size-4" />
        </DropdownMenuPrimitive.ItemIndicator>
      </span>
      {children}
    </DropdownMenuPrimitive.CheckboxItem>
  );
}

function DropdownMenuRadioGroup({
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.RadioGroup>) {
  return (
    <DropdownMenuPrimitive.RadioGroup
      data-slot="dropdown-menu-radio-group"
      {...props}
    />
  );
}

function DropdownMenuRadioItem({
  className,
  children,
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.RadioItem>) {
  return (
    <DropdownMenuPrimitive.RadioItem
      data-slot="dropdown-menu-radio-item"
      className={cn(
        "focus:bg-accent focus:text-accent-foreground relative flex cursor-default items-center gap-2 rounded-sm py-1.5 pr-2 pl-8 text-sm outline-hidden select-none data-[disabled]:pointer-events-none data-[disabled]:opacity-50 [&_svg]:pointer-events-none [&_svg]:shrink-0 [&_svg:not([class*='size-'])]:size-4",
        className,
      )}
      {...props}
    >
      <span className="pointer-events-none absolute left-2 flex size-3.5 items-center justify-center">
        <DropdownMenuPrimitive.ItemIndicator>
          <CircleIcon className="size-2 fill-current" />
        </DropdownMenuPrimitive.ItemIndicator>
      </span>
      {children}
    </DropdownMenuPrimitive.RadioItem>
  );
}

function DropdownMenuLabel({
  className,
  inset,
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Label> & {
  inset?: boolean;
}) {
  return (
    <DropdownMenuPrimitive.Label
      data-slot="dropdown-menu-label"
      data-inset={inset}
      className={cn(
        'px-2 py-1.5 text-sm font-medium data-[inset]:pl-8',
        className,
      )}
      {...props}
    />
  );
}

function DropdownMenuSeparator({
  className,
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Separator>) {
  return (
    <DropdownMenuPrimitive.Separator
      data-slot="dropdown-menu-separator"
      className={cn('bg-border -mx-1 my-1 h-px', className)}
      {...props}
    />
  );
}

function DropdownMenuShortcut({
  className,
  ...props
}: React.ComponentProps<'span'>) {
  return (
    <span
      data-slot="dropdown-menu-shortcut"
      className={cn(
        'text-muted-foreground ml-auto text-xs tracking-widest',
        className,
      )}
      {...props}
    />
  );
}

function DropdownMenuSub({
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.Sub>) {
  return <DropdownMenuPrimitive.Sub data-slot="dropdown-menu-sub" {...props} />;
}

function DropdownMenuSubTrigger({
  className,
  inset,
  children,
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.SubTrigger> & {
  inset?: boolean;
}) {
  return (
    <DropdownMenuPrimitive.SubTrigger
      data-slot="dropdown-menu-sub-trigger"
      data-inset={inset}
      className={cn(
        "focus:bg-accent focus:text-accent-foreground data-[state=open]:bg-accent data-[state=open]:text-accent-foreground [&_svg:not([class*='text-'])]:text-muted-foreground flex cursor-default items-center gap-2 rounded-sm px-2 py-1.5 text-sm outline-hidden select-none data-[inset]:pl-8 [&_svg]:pointer-events-none [&_svg]:shrink-0 [&_svg:not([class*='size-'])]:size-4",
        className,
      )}
      {...props}
    >
      {children}
      <ChevronRightIcon className="ml-auto size-4" />
    </DropdownMenuPrimitive.SubTrigger>
  );
}

function DropdownMenuSubContent({
  className,
  ...props
}: React.ComponentProps<typeof DropdownMenuPrimitive.SubContent>) {
  return (
    <DropdownMenuPrimitive.SubContent
      data-slot="dropdown-menu-sub-content"
      className={cn(
        'bg-popover text-popover-foreground data-[side=bottom]:slide-in-from-top-2 data-[side=left]:slide-in-from-right-2 data-[side=right]:slide-in-from-left-2 data-[side=top]:slide-in-from-bottom-2 data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-95 data-[state=open]:animate-in data-[state=open]:fade-in-0 data-[state=open]:zoom-in-95 z-200 min-w-32 origin-(--radix-dropdown-menu-content-transform-origin) overflow-hidden rounded-md border p-1 shadow-md',
        className,
      )}
      {...props}
    />
  );
}

/** One row of an ActionMenu. */
type MenuOption = {
  label: string;
  onClick: (event: Event) => void;
  /** A lucide icon, or an element for anything else (a ConnectorIcon). */
  icon?: LucideIcon | React.ReactElement;
  /** A destructive last row gets a rule above it from the menu itself. */
  variant?: 'default' | 'destructive';
  disabled?: boolean;
};

function MenuOptionItem({ option }: { option: MenuOption }) {
  return (
    <DropdownMenuItem
      variant={option.variant}
      disabled={option.disabled}
      onSelect={(event) => option.onClick(event)}
    >
      {React.isValidElement(option.icon)
        ? option.icon
        : option.icon && <option.icon aria-hidden="true" />}
      <span>{option.label}</span>
    </DropdownMenuItem>
  );
}

type ActionMenuSize = 'row' | 'toolbar' | 'panel';

// The three dots by host: a 32 pill in a row or a panel header, a 36 pill in
// page chrome (IconButton's table for a borderless icon button).
const triggerSizes: Record<
  ActionMenuSize,
  { place: 'row' | 'chrome'; size: 'icon-sm' | 'icon' }
> = {
  row: { place: 'row', size: 'icon-sm' },
  panel: { place: 'row', size: 'icon-sm' },
  toolbar: { place: 'chrome', size: 'icon' },
};

const stopPropagation = (event: React.SyntheticEvent) =>
  event.stopPropagation();

type ActionMenuProps = {
  options: MenuOption[];
  /** Rows a shrunk ActionBar moved in: drawn first, a rule after them. */
  overflow?: MenuOption[];
  align?: 'start' | 'center' | 'end';
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  /**
   * The menu panel's width: `default` at least 144px, `sm` at least 128px
   * (the plain DropdownMenuContent), `lg` at least 192px, `fixed` 160px.
   */
  menuWidth?: 'default' | 'sm' | 'lg' | 'fixed';
} & (
  | {
      trigger?: undefined;
      triggerLabel: string;
      disabled?: boolean;
      className?: string;
      triggerTestId?: string;
      size?: ActionMenuSize;
      /** The trigger's glyph: ActionBar's » overflow is `ChevronsRight`. */
      icon?: LucideIcon;
      /**
       * The menu's last action just succeeded (Copy link): the host sets it
       * for 2 seconds, and the trigger shows a full-contrast tick, as
       * CopyButton does. It keeps its name and still opens the menu.
       */
      confirmed?: boolean;
      tooltip?: undefined;
    }
  | {
      /**
       * A labelled trigger of the caller's (a "Download" or "Actions"
       * Button, a title button) in place of the three dots. It is not on a
       * clickable card, so its clicks propagate as usual.
       */
      trigger: React.ReactElement;
      /** The tooltip of an icon-only `trigger` (SplitButton's chevron). */
      tooltip?: string;
      triggerLabel?: undefined;
      disabled?: undefined;
      className?: undefined;
      triggerTestId?: undefined;
      size?: undefined;
      icon?: undefined;
      confirmed?: undefined;
    }
);

/**
 * The menu of actions for a card, tile, row or labelled button: an
 * EllipsisVertical icon trigger (or the caller's `trigger`) and one item per
 * option, icon first.
 *
 * With the three dots, clicks and keys on the trigger and the menu stop
 * propagating, because the menu usually sits inside a clickable card and a
 * portal still bubbles through the React tree. The trigger is a pill at
 * every size: in a row a 32px `ghost-on-accent` one, since most hosts turn
 * bg-accent while the pointer is on them; in a page header or toolbar
 * (`size="toolbar"`) a 36px `ghost-muted` one like the icon buttons there,
 * with its tooltip below; in a panel or reader header (`size="panel"`) the
 * same at 32px, beside its Expand and X. The destructive options at the end
 * get one rule above the first of them, unless they are all there is.
 *
 * @param options The menu rows.
 * @param overflow Rows an ActionBar moved in, drawn above `options`.
 * @param trigger A labelled trigger element instead of the three dots.
 * @param tooltip The tooltip of an icon-only `trigger`; a labelled one has
 *   none.
 * @param size `row` (a card, tile or row; the default), `toolbar` or `panel`.
 * @param triggerLabel The three-dots trigger's accessible name.
 * @param className Layout classes for the three-dots trigger.
 * @param triggerTestId A `data-testid` for the three-dots trigger.
 * @param menuWidth The menu panel's width.
 * @param icon The three-dots trigger's glyph.
 * @param confirmed Shows a full-contrast tick in the glyph's place.
 */
function ActionMenu({
  options,
  overflow = [],
  trigger,
  tooltip,
  triggerLabel,
  align = 'end',
  open,
  onOpenChange,
  disabled,
  className,
  triggerTestId,
  size = 'row',
  menuWidth = 'default',
  icon = EllipsisVertical,
  confirmed = false,
}: ActionMenuProps) {
  // Toolbar and panel triggers stand on a plain surface: ghost-muted, tooltip below.
  const plain = size !== 'row';
  const Icon = confirmed ? CheckIcon : icon;
  // The first of the trailing run of destructive options (its length when
  // the last option is not destructive).
  let ruleAt = options.length;
  while (ruleAt > 0 && options[ruleAt - 1].variant === 'destructive') ruleAt--;
  // Closing the menu hands focus back to the trigger, which would reopen its
  // tooltip over the next row; that one focus doesn't show it.
  const [tipOpen, setTipOpen] = React.useState(false);
  const skipTip = React.useRef(false);
  return (
    <DropdownMenu
      open={open}
      onOpenChange={(next) => {
        if (next) setTipOpen(false);
        else skipTip.current = true;
        onOpenChange?.(next);
      }}
    >
      {trigger && !tooltip ? (
        <DropdownMenuTrigger asChild>{trigger}</DropdownMenuTrigger>
      ) : (
        <Tooltip
          open={tipOpen}
          onOpenChange={(next) => {
            if (next && skipTip.current) {
              skipTip.current = false;
              return;
            }
            setTipOpen(next);
          }}
        >
          {/* Menu trigger outermost, so the button keeps its data-slot. */}
          <DropdownMenuTrigger asChild>
            <TooltipTrigger asChild>
              {trigger ?? (
                <Button
                  type="button"
                  variant={plain ? 'ghost-muted' : 'ghost-on-accent'}
                  place={triggerSizes[size].place}
                  size={triggerSizes[size].size}
                  shape="pill"
                  aria-label={triggerLabel}
                  disabled={disabled}
                  data-testid={triggerTestId}
                  data-confirmed={confirmed || undefined}
                  className={cn(confirmed && 'text-foreground', className)}
                  onClick={stopPropagation}
                  onKeyDown={stopPropagation}
                >
                  <Icon aria-hidden="true" />
                </Button>
              )}
            </TooltipTrigger>
          </DropdownMenuTrigger>
          <TooltipContent side={plain ? 'bottom' : undefined}>
            {tooltip ?? triggerLabel}
          </TooltipContent>
        </Tooltip>
      )}
      <DropdownMenuContent
        align={align}
        className={
          menuWidth === 'sm'
            ? 'min-w-32'
            : menuWidth === 'lg'
              ? 'min-w-48'
              : menuWidth === 'fixed'
                ? 'w-40'
                : 'min-w-36'
        }
        onClick={stopPropagation}
        onKeyDown={stopPropagation}
      >
        {overflow.map((option) => (
          <MenuOptionItem key={option.label} option={option} />
        ))}
        {overflow.length > 0 && options.length > 0 ? (
          <DropdownMenuSeparator />
        ) : null}
        {options.map((option, index) => (
          <React.Fragment key={option.label}>
            {/* One rule sets the trailing destructive rows apart; none at the
                top, so a menu of only destructive rows has none. */}
            {index > 0 && index === ruleAt ? <DropdownMenuSeparator /> : null}
            <MenuOptionItem option={option} />
          </React.Fragment>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

export {
  ActionMenu,
  type MenuOption,
  DropdownMenu,
  DropdownMenuPortal,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuLabel,
  DropdownMenuItem,
  DropdownMenuCheckboxItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuShortcut,
  DropdownMenuSub,
  DropdownMenuSubTrigger,
  DropdownMenuSubContent,
};
