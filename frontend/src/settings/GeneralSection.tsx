import type { ReactNode } from 'react';

import { Card } from '../components/ui/card';
import { SectionHeader } from '../components/ui/section-header';

/** A full-width group of settings on the General page. */
export default function GeneralSection({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <section className="flex flex-col gap-3">
      <SectionHeader size="sm" title={title} />
      <Card variant="subtle">{children}</Card>
    </section>
  );
}
