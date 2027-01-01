// A file is shown with what is in it. The listener is on this machine.

import { Listener } from '../visuals/listener';
import { expect, test } from './app';
import { docx, pdf, pptx, xlsx } from './files';

test('a file loads nothing from the internet', async ({ app }) => {
  const listener = await Listener.start();
  const url = (name: string) => `http://127.0.0.1:${listener.port}/${name}`;
  const act = (action: string) => `/OpenAction<<${action}>>`;
  const files = [
    [
      'docx',
      docx('Hello', { pictures: [url('picture')], links: [url('link')] }),
    ],
    ['xlsx', xlsx({ Costs: [[`=WEBSERVICE("${url('service')}")`]] })],
    ['pptx', pptx([url('slide')])],
    ['pdf', pdf([{}], act(`/S/URI/URI(${url('uri')})`))],
    ['pdf', pdf([{}], act(`/S/SubmitForm/F<</FS/URL/F(${url('submit')})>>`))],
    [
      'pdf',
      pdf([{}], act(`/S/GoToR/F<</FS/URL/F(${url('remote')})>>/D[0/Fit]`)),
    ],
    [
      'pdf',
      pdf([{ links: [url('link'), '/S/Launch/F(/bin/sh)/NewWindow true'] }]),
    ],
  ] as const;
  for (const [kind, file] of files) {
    expect(await app.show(kind, file)).toBe('drawn');
    await app.page.waitForTimeout(500);
    expect(await app.said()).toEqual([{ type: 'drawn' }]);
  }
  expect(app.page.context().pages()).toHaveLength(1);
  expect(listener.heard).toEqual([]);
  listener.stop();
});
