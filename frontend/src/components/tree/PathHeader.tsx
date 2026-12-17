import { SourceHeaderStatus } from '@/components/tree/folderTrail';
import type { ReactNode } from 'react';
import { useContext, Fragment, useEffect, useRef } from 'react';

import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from '../ui/breadcrumb';
import { useSourceFolderTrail } from './folderTrail';

export type Crumb = { label: string; onSelect?: () => void };

/**
 * The header of every source view (files, chunks, wiki, graph): the crumbs
 * (Sources, the source, its folders, the open file and chunk), the source
 * kind's badge, and actions (Test retrieval, the kind's primary action) on
 * the right with the source's ⋯ (`menu`) always last; the byline (the source's counts and a one-sentence explainer)
 * goes under the row. Up one level is a crumb, as on the Tools and Teams
 * detail pages (DetailBreadcrumb), never a back arrow. The crumbs stay on one
 * line: parents truncate, and the last crumb is the current one. A source
 * opened inside a Knowledge folder puts that folder's trail after the root
 * (`SourceFolderTrail`).
 */
export default function PathHeader({
  root,
  parents,
  segments = [],
  badge,
  byline,
  actions,
  menu,
}: {
  /** The first crumb: Sources, or the source when a host draws Sources. */
  root: Crumb;
  /**
   * The crumbs between the root and the segments: the Knowledge folder the
   * source was opened in, from `SourceFolderTrail` unless given. An embedded
   * tree, whose root is the source itself, passes none.
   */
  parents?: Crumb[];
  segments?: Crumb[];
  /** The source kind (a neutral Badge), after the crumbs. */
  badge?: ReactNode;
  /** Muted meta line under the row. */
  byline?: ReactNode;
  actions?: ReactNode;
  /** The source's ⋯ (an ActionMenu, size `toolbar`), after the actions. */
  menu?: ReactNode;
}) {
  const status = useContext(SourceHeaderStatus);
  const folderTrail = useSourceFolderTrail();
  const crumbs = [root, ...(parents ?? folderTrail), ...segments];

  // A crumb step replaces the focused button (it becomes the current crumb,
  // or goes), which would drop focus to <body>. Once the trail changes,
  // focus lands on the new current crumb instead.
  const currentRef = useRef<HTMLSpanElement>(null);
  const refocusRef = useRef(false);
  const trail = crumbs.map((crumb) => crumb.label).join('/');
  useEffect(() => {
    if (!refocusRef.current) return;
    refocusRef.current = false;
    currentRef.current?.focus();
  }, [trail]);
  const select = (crumb: Crumb) => {
    refocusRef.current = true;
    crumb.onSelect?.();
  };

  return (
    <div className="flex flex-col gap-2">
      <div className="flex min-h-9.5 flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex w-full min-w-0 flex-wrap items-center gap-3 sm:w-auto">
          <Breadcrumb className="min-w-0">
            <BreadcrumbList>
              {crumbs.map((crumb, index) => {
                const isLast = index === crumbs.length - 1;
                return (
                  <Fragment key={`${index}-${crumb.label}`}>
                    {index > 0 ? (
                      <BreadcrumbSeparator className="shrink-0" />
                    ) : null}
                    <BreadcrumbItem>
                      {isLast ? (
                        <BreadcrumbPage ref={currentRef} tabIndex={-1}>
                          {crumb.label}
                        </BreadcrumbPage>
                      ) : crumb.onSelect ? (
                        <BreadcrumbLink asChild>
                          <button
                            type="button"
                            title={crumb.label}
                            onClick={() => select(crumb)}
                          >
                            {crumb.label}
                          </button>
                        </BreadcrumbLink>
                      ) : (
                        // Not a link, so BreadcrumbLink's parent cap is set by hand.
                        <span
                          title={crumb.label}
                          className="max-w-[16ch] truncate"
                        >
                          {crumb.label}
                        </span>
                      )}
                    </BreadcrumbItem>
                  </Fragment>
                );
              })}
            </BreadcrumbList>
          </Breadcrumb>
          {badge || status ? (
            <span className="flex min-w-0 flex-wrap gap-1">
              {badge}
              {status}
            </span>
          ) : null}
        </div>
        {actions || menu ? (
          <div className="flex w-full flex-row flex-nowrap items-center justify-end gap-2 sm:w-auto">
            {actions}
            {menu}
          </div>
        ) : null}
      </div>
      {byline ? (
        <p className="text-muted-foreground text-sm">{byline}</p>
      ) : null}
    </div>
  );
}
