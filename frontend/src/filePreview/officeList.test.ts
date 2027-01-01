import { readRows } from './officeList';

const noPause = () => undefined;
const read = (xml: string) => readRows(xml, noPause);
/** The one row of a list, as an object. */
const row = async (xml: string) => {
  const [{ tag, values }] = await read(xml);
  return { tag, ...Object.fromEntries(values) };
};

describe('what the list says', () => {
  it('reads the rows in their order', async () => {
    const rows = await read(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
      <Types xmlns="urn:x">
        <Default Extension="xml" ContentType="application/xml"/>
        <Override PartName="/a.xml" ContentType="b"></Override>
      </Types>`,
    );
    expect(rows.map(({ tag, values }) => [tag, ...values.values()])).toEqual([
      ['Default', 'xml', 'application/xml'],
      ['Override', '/a.xml', 'b'],
    ]);
  });

  it.each([
    ['a prefix', '<n:Default Extension="xml"/>'],
    ['any other prefix', '<пр-1.a:Default Extension="xml"/>'],
    ['single quotes', "<Default Extension='xml'/>"],
    ['room around everything', '<Default\n\tExtension \r\n=  "xml"  />'],
    [
      'attributes nobody asked for',
      '<Default a="1" n:Extension="2" Extension="xml" b=\'"\'/>',
    ],
    ['a sign that ends a tag in a value', '<Default a="/>" Extension="xml"/>'],
    [
      'a comment',
      '<!-- <Default Extension="no"/> --><Default Extension="xml"/>',
    ],
    [
      'a dash in a comment',
      '<!-- - > -- ><Default/> --><Default Extension="xml"/>',
    ],
    [
      'CDATA',
      '<![CDATA[<Default Extension="no"/>]] >]]><Default Extension="xml"/>',
    ],
    [
      'a note to a program',
      '<?x <Default Extension="no"/> ?><Default Extension="xml"/>',
    ],
  ])('knows a row with %s', async (_what, xml) => {
    expect(await row(`<Types>${xml}</Types>`)).toEqual({
      tag: 'Default',
      Extension: 'xml',
    });
  });

  it.each([
    ['&amp;&lt;&gt;&quot;&apos;', '&<>"\''],
    ['a&#47;b&#x2F;c&#x2f;d', 'a/b/c/d'],
    ['&amp;lt;', '&lt;'],
    ['&#x1F600;', '\u{1F600}'],
    ['a\tb\nc', 'a b c'],
  ])('reads %j in a value as %j', async (written, meant) => {
    expect(await row(`<Relationship Target="${written}"/>`)).toEqual({
      tag: 'Relationship',
      Target: meant,
    });
  });

  // The browser's own parser is the judge of what the list means.
  it('reads the same as the browser', async () => {
    const xml = `<n:Relationships xmlns:n="urn:x"><n:Relationship Type="a" Target='b"&amp;c'/><n:Other Type="no"/><!-- x --><n:Relationship Id="1" Target="d&#101;"></n:Relationship></n:Relationships>`;
    const list = new DOMParser().parseFromString(xml, 'application/xml');
    const expected = [...list.querySelectorAll('*')]
      .filter((one) => one.localName === 'Relationship')
      .map((one) => one.getAttribute('Target'));
    const rows = await read(xml);
    expect(rows.map(({ values }) => values.get('Target'))).toEqual(expected);
  });
});

describe('a list it does not understand', () => {
  it.each([
    ['words of its own', '<!DOCTYPE x [<!ENTITY a "b">]><Default/>'],
    ['a word nobody knows', '<Default Extension="&a;"/>'],
    ['an & that stands alone', '<Default Extension="a & b"/>'],
    ['no such character', '<Default Extension="&#x110000;"/>'],
    ['no quotes', '<Default Extension=xml/>'],
    ['a quote that never ends', '<Default Extension="xml/>'],
    ['a name without a value', '<Default Extension/>'],
    ['a value without a name', '<Default ="xml"/>'],
    ['a value twice', '<Default Extension="a" Extension="b"/>'],
    ['no room between two values', '<Default Extension="a"ContentType="b"/>'],
    ['a tag in a value', '<Default Extension="<a/>"/>'],
    ['a tag that never ends', '<Default Extension="a"'],
    ['a tag without a name', '<Default>< /Default>'],
    ['a comment that never ends', '<Default/><!-- a'],
    ['CDATA that never ends', '<Default/><![CDATA[ a'],
    ['a tag that is never closed', '<Types><Default/>'],
    ['a tag closed by another', '<Types><Default></Types></Default>'],
    ['a tag closed but not opened', '<Default/></Types>'],
    // UTF-16, read as UTF-8 like every list.
    ['two bytes for a letter', '\uFFFD\uFFFD<\0D\0e\0f\0a\0u\0l\0t\0/\0>\0'],
  ])('refuses %s', async (_what, xml) => {
    await expect(read(xml)).rejects.toThrow();
  });
});

describe('a long list', () => {
  const LENGTH = 1024 * 1024;
  const fill = (part: string) => part.repeat(LENGTH / part.length);
  const value = (text: string) => `<Default Extension="${text}"/>`;
  const lists = {
    'tags in tags': fill('<a>'),
    'attributes in one tag': `<a ${fill('b=""  ')}`,
    'a long name': `<${fill('a')}`,
    'a long name of a value': `<a ${fill('b')}`,
    'only room': `<a ${fill(' ')}`,
    'room before a value': `<a b${fill(' ')}`,
    'signs that open a tag': fill('<'),
    'signs that open a comment': fill('<!--'),
    'comments that almost end': `<!--${fill('--')}`,
    'signs that open CDATA': fill('<![CDATA['),
    quotes: `<a b="${fill(`' " `)}`,
    'words that never end': value(fill('&')),
    'one word that never ends': value(`&${fill('a')}`),
    'a number that never ends': value(`&#${fill('1')};`),
    'many good words': value(fill('&amp;')),
  };
  it.each(Object.entries(lists))('goes once over %s', async (_what, xml) => {
    const from = performance.now();
    await read(xml).catch(() => undefined);
    expect(performance.now() - from).toBeLessThan(1000);
  });

  it('lets the page have its turn after each tag and each value', async () => {
    const turns = vi.fn();
    await readRows(`<a>${'<b c="" d=""/>'.repeat(1000)}</a>`, turns);
    expect(turns.mock.calls.length).toBeGreaterThanOrEqual(3000);
  });
});
