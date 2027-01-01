// The frame's own scripts (docsgpt/file_viewer/frame_src): what can be tested
// without a browser. tests/e2e/file-viewer tests the frame as a whole.
import fit from '../../../docsgpt/file_viewer/frame_src/fit.js?raw';
import fonts from '../../../docsgpt/file_viewer/frame_src/fonts.js?raw';

type Column = { left: number; right: number };
type Part = { name: string; text: string };

const frame = new Function(
  `${fit}
  ${fonts}
  return { textZoom, intoView, usualColumn, steppedZoom, fontsNamed, fontsOf, officeFont };`,
)() as {
  textZoom: (column: Column | null, box: number, whole: number) => number;
  intoView: (
    own: Column,
    column: Column,
    zoom: number,
    box: number,
  ) => { scale: number; shift: number } | null;
  usualColumn: (columns: Column[], width: number) => Column | null;
  steppedZoom: (zoom: number, to: 'in' | 'out') => number;
  fontsNamed: (kind: string, parts: Part[]) => string[];
  fontsOf: (kind: string, bytes: Uint8Array) => Promise<string[]>;
  officeFont: (name: string, src: ArrayBuffer) => object;
};

describe('fitting the text', () => {
  // A letter page is 816 px wide, its column 624 px.
  const column = { left: -312, right: 312 };

  it('fills the box, with a little room at each side', () => {
    expect(frame.textZoom(column, 524, 0.6)).toBeCloseTo(500 / 624);
  });

  it('is never larger than the file itself', () => {
    expect(frame.textZoom(column, 2000, 0.6)).toBe(1);
  });

  it('is not offered when the text would hardly grow', () => {
    expect(frame.textZoom(column, 524, 0.75)).toBeNull();
    expect(frame.textZoom(column, 2000, 1)).toBeNull();
    expect(frame.textZoom(null, 524, 0.6)).toBeNull();
  });

  it('leaves a page alone when all of it can be seen', () => {
    expect(frame.intoView(column, column, 0.8, 524)).toBeNull();
  });

  it('makes a page with a wide table smaller, and centres it', () => {
    const own = { left: -312, right: 700 };
    const move = frame.intoView(own, column, 0.8, 524);
    expect(move?.scale).toBeCloseTo(500 / (1012 * 0.8));
    const { scale, shift } = move!;
    expect(own.left * 0.8 * scale + shift).toBeCloseTo(-250);
    expect(own.right * 0.8 * scale + shift).toBeCloseTo(250);
  });

  it('only moves a page whose text stands more to one side', () => {
    const own = { left: -100, right: 400 };
    const move = frame.intoView(own, column, 0.8, 524);
    expect(move?.scale).toBe(1);
    expect(own.right * 0.8 + move!.shift).toBeLessThanOrEqual(262);
  });
});

describe('the column of a file', () => {
  it('is that of its usual pages, not of the widest', () => {
    const usual = { left: -300, right: 300 };
    const wide = { left: -390, right: 390 };
    expect(frame.usualColumn([usual, wide, usual, usual], 816)).toEqual(usual);
  });

  it('holds a page that is a little wider', () => {
    const pages = [
      { left: -300, right: 280 },
      { left: -290, right: 300 },
    ];
    expect(frame.usualColumn(pages, 816)).toEqual({ left: -300, right: 300 });
  });

  it('is unknown for a form, a drawing or a file without text', () => {
    expect(frame.usualColumn([{ left: -50, right: 90 }], 816)).toBeNull();
    expect(frame.usualColumn([], 816)).toBeNull();
  });
});

describe('zoom steps', () => {
  it('go up and down by a quarter, in round numbers', () => {
    expect(frame.steppedZoom(1, 'in')).toBe(1.25);
    expect(frame.steppedZoom(1.25, 'out')).toBe(1);
    expect(frame.steppedZoom(0.68, 'in')).toBe(0.85);
  });

  it('end at 25% and at 400%', () => {
    expect(frame.steppedZoom(0.25, 'out')).toBe(0.25);
    expect(frame.steppedZoom(4, 'in')).toBe(4);
  });
});

describe('the fonts of an Office file', () => {
  const styles = (text: string) => [{ name: 'word/styles.xml', text }];

  it('are the free ones of the same width', () => {
    const text = `<w:rFonts w:ascii="Calibri" w:hAnsi="Times New Roman"/>
      <w:rFonts w:ascii='Courier New'/><a:latin typeface="Arial"/>
      <w:rFonts w:ascii="cambria" w:cs="Comic Sans MS"/>`;
    expect(frame.fontsNamed('docx', styles(text))).toEqual([
      'font/Carlito-Regular',
      'font/LiberationSerif-Regular',
      'font/LiberationMono-Regular',
      'font/LiberationSans-Regular',
      'font/Caladea-Regular',
    ]);
  });

  it('come in bold and italic only when the file has such text', () => {
    const bold = '<w:rFonts w:ascii="Calibri"/><w:b/>';
    expect(frame.fontsNamed('docx', styles(bold))).toEqual([
      'font/Carlito-Regular',
      'font/Carlito-Bold',
    ]);
    expect(frame.fontsNamed('docx', styles(`${bold}<w:i/>`))).toHaveLength(4);
    const slide = '<a:latin typeface="Calibri"/><a:rPr lang="en" b="1"/>';
    expect(
      frame.fontsNamed('pptx', [
        { name: 'ppt/slides/slide1.xml', text: slide },
      ]),
    ).toEqual(['font/Carlito-Regular', 'font/Carlito-Bold']);
  });

  it('are those of the theme only when the text asks for them', () => {
    const theme = {
      name: 'word/theme/theme1.xml',
      text: '<a:latin typeface="Cambria"/><a:font script="Arab" typeface="Arial"/>',
    };
    expect(frame.fontsNamed('docx', [theme])).toEqual([
      'font/LiberationSerif-Regular',
    ]);
    expect(
      frame.fontsNamed('docx', [
        theme,
        ...styles('<w:rFonts w:asciiTheme="minorHAnsi"/>'),
      ]),
    ).toEqual(['font/Caladea-Regular']);
  });

  it('are the usual ones when the file names none or cannot be read', async () => {
    const page = new TextEncoder().encode('<html>no archive</html>');
    await expect(frame.fontsOf('docx', page)).resolves.toEqual([
      'font/LiberationSerif-Regular',
    ]);
    await expect(frame.fontsOf('xlsx', new Uint8Array())).resolves.toEqual([
      'font/Carlito-Regular',
    ]);
  });

  it('keeps the workbook fallback when a second font is named', () => {
    const text =
      '<fonts><font><sz val="11"/></font><font><name val="Arial"/></font></fonts>';
    expect(frame.fontsNamed('xlsx', [{ name: 'xl/styles.xml', text }])).toEqual(
      ['font/LiberationSans-Regular', 'font/Carlito-Regular'],
    );
  });

  it('get the names office-engine knows them by', () => {
    const src = new ArrayBuffer(1);
    expect(frame.officeFont('font/LiberationSans-BoldItalic', src)).toEqual({
      family: 'Liberation Sans',
      weight: 700,
      style: 'italic',
      src,
    });
  });
});
