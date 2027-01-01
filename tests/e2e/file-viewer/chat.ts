import type { Page } from '@playwright/test';

import { API_PORT, APP_URL } from './ports';

/** One stored artifact beside a chat, with the actual app and viewer pages. */
export async function openArtifact(
  page: Page,
  {
    filename,
    mime,
    body,
    kind = 'file',
    spec = null,
  }: {
    filename: string;
    mime: string;
    body: string | Buffer;
    kind?: string;
    spec?: unknown;
  },
) {
  const FILE = { id: 'word', filename, version: 1 };
  const TIME = '2027-01-01T00:00:00Z';
  const ANSWERS: Record<string, unknown> = {
    '/api/config': { auth_type: null, requires_auth: false },
    '/api/get_conversations': [{ id: 'chat', name: 'A chat' }],
    '/api/get_single_conversation': {
      name: 'A chat',
      queries: [
        {
          prompt: 'Write a report',
          response: 'Here it is.',
          message_id: 'answer',
          status: 'complete',
          sources: [],
          tool_calls: [
            {
              tool_name: 'code_executor',
              action_name: 'run_code',
              call_id: 'call',
              arguments: {},
              status: 'completed',
              result: 'ok',
              artifacts: [{ ...FILE, title: FILE.filename }],
            },
          ],
          timestamp: TIME,
        },
      ],
    },
    '/api/artifacts/word': {
      success: true,
      artifact: {
        id: 'word',
        kind,
        title: FILE.filename,
        current_version: 1,
        spec,
        versions: [
          {
            version: 1,
            mime_type: mime,
            filename: FILE.filename,
            size: Buffer.byteLength(body),
            sha256: null,
            preview_text: null,
            produced_by: { tool: 'code_executor' },
            created_at: TIME,
          },
        ],
      },
    },
  };

  const headers = {
    'access-control-allow-origin': '*',
    'access-control-allow-headers': '*',
  };
  await page.route(`http://127.0.0.1:${API_PORT}/**`, (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === '/api/file-viewer') return route.continue();
    if (pathname === '/api/artifacts/word/download')
      return route.fulfill({
        headers,
        contentType: mime,
        body,
      });
    const json = ANSWERS[pathname];
    return route.fulfill({
      status: json ? 200 : 404,
      headers,
      json: json ?? {},
    });
  });
  await page.goto(`${APP_URL}/c/chat`);
  await page.getByText(FILE.filename, { exact: true }).first().click();
}
