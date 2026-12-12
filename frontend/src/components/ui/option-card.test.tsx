import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { OptionCard } from './option-card';
import { StatusTag } from './status-mark';

describe('OptionCard', () => {
  it('renders a whole-card button with icon and title', () => {
    const html = renderToStaticMarkup(
      <OptionCard icon={<svg />} title="Crawler" />,
    );
    expect(html).toMatch(/^<button/);
    expect(html).toContain('Crawler');
    expect(html).toContain('cursor-pointer');
    expect(html).toContain('data-slot="option-card-icon"');
  });

  it('omits the description line when none is given', () => {
    const html = renderToStaticMarkup(
      <OptionCard icon={<svg />} title="GitHub" />,
    );
    expect(html).not.toContain('data-slot="card-description"');
  });

  it('marks the selected tile and fills its icon', () => {
    const html = renderToStaticMarkup(
      <OptionCard
        icon={<svg />}
        title="Classic Agent"
        description="One model, tools and sources."
        selected
      />,
    );
    expect(html).toContain('data-selected="true"');
    expect(html).toContain('data-[selected=true]:border-primary');
    expect(html).toContain('data-[selected=true]:bg-primary/5');
    expect(html).toContain('aria-checked="true"');
    expect(html).toContain('bg-primary text-primary-foreground');
    expect(html).toContain('One model, tools and sources.');
  });

  it('is a plain button when it is not part of a single-select picker', () => {
    const html = renderToStaticMarkup(
      <OptionCard icon={<svg />} title="Upload File" />,
    );
    expect(html).not.toContain('role="radio"');
    expect(html).not.toContain('aria-checked');
  });

  it('is an unchecked radio when selected={false} is passed', () => {
    const html = renderToStaticMarkup(
      <OptionCard icon={<svg />} title="Workflow Agent" selected={false} />,
    );
    expect(html).toContain('role="radio"');
    expect(html).toContain('aria-checked="false"');
  });

  it('draws a status under the title, before the description', () => {
    const html = renderToStaticMarkup(
      <OptionCard
        icon={<svg />}
        title="Amazon S3"
        description="Sync documents from an S3 bucket."
        status={<StatusTag level="warning" label="Needs reconnecting" />}
      />,
    );
    const title = html.indexOf('Amazon S3');
    const tag = html.indexOf('data-status-level="warning"');
    const description = html.indexOf('Sync documents from an S3 bucket.');
    expect(tag).toBeGreaterThan(title);
    expect(description).toBeGreaterThan(tag);
    // The tag sits in the title's column, not beside the icon.
    const column = html.match(
      /<span class="flex min-w-0 flex-col gap-1">(.*?)<\/span><\/span><\/button>/,
    )?.[1];
    expect(column).toContain('data-status-level="warning"');
    expect(column).toContain('Needs reconnecting');
  });
});
