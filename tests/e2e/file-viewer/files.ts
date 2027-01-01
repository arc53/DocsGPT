// Small files of every kind, made here: no file of somebody else is in the
// repository.

import { readFileSync } from 'node:fs';
import path from 'node:path';
import { crc32, deflateRawSync } from 'node:zlib';

const FILES = path.join(import.meta.dirname, 'files');
/** Both ask for the word "secret". */
export const PASSWORD_XLSX = readFileSync(path.join(FILES, 'password.xlsx'));
export const PASSWORD_PDF = readFileSync(path.join(FILES, 'password.pdf'));

const xml = (text: string) =>
  text
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('"', '&quot;');

// ---------- Word, Excel and PowerPoint: ZIP archives of XML

type Parts = Record<string, string | Buffer>;

export function zip(parts: Parts): Buffer {
  const local: Buffer[] = [];
  const central: Buffer[] = [];
  let at = 0;
  for (const [name, content] of Object.entries(parts)) {
    const data = Buffer.from(content);
    const packed = deflateRawSync(data);
    const sizes = Buffer.alloc(18);
    sizes.writeUInt16LE(8, 0); // deflated
    sizes.writeUInt32LE(crc32(data), 6);
    sizes.writeUInt32LE(packed.length, 10);
    sizes.writeUInt32LE(data.length, 14);
    const lengths = Buffer.from([Buffer.byteLength(name), 0, 0, 0]);
    const version = Buffer.from([20, 0, 0, 0]);
    const place = Buffer.alloc(14);
    place.writeUInt32LE(at, 10);
    const entry = [
      Buffer.from('PK\x03\x04'),
      version,
      sizes,
      lengths,
      Buffer.from(name),
      packed,
    ];
    local.push(...entry);
    central.push(
      Buffer.from('PK\x01\x02'),
      Buffer.from([20, 0]),
      version,
      sizes,
      lengths,
      place.subarray(0, 14),
      Buffer.from(name),
    );
    at += Buffer.concat(entry).length;
  }
  const directory = Buffer.concat(central);
  const end = Buffer.alloc(22);
  end.write('PK\x05\x06', 'latin1');
  end.writeUInt16LE(Object.keys(parts).length, 8);
  end.writeUInt16LE(Object.keys(parts).length, 10);
  end.writeUInt32LE(directory.length, 12);
  end.writeUInt32LE(at, 16);
  return Buffer.concat([...local, directory, end]);
}

const PACKAGE = 'http://schemas.openxmlformats.org/package/2006';
const OFFICE = 'http://schemas.openxmlformats.org/officeDocument/2006';
const DRAWING = 'http://schemas.openxmlformats.org/drawingml/2006/main';
const PICTURE = 'http://schemas.openxmlformats.org/drawingml/2006/picture';
const FORMAT = 'application/vnd.openxmlformats-officedocument';

type Relation = [type: string, target: string];
/** What a part refers to; an address counts as outside. */
const relations = (all: Relation[]) =>
  `<Relationships xmlns="${PACKAGE}/relationships">${all
    .map(
      ([type, target], index) =>
        `<Relationship Id="r${index + 1}" Type="${OFFICE}/relationships/${type}" Target="${xml(target)}"${/^\w+:/.test(target) ? ' TargetMode="External"' : ''}/>`,
    )
    .join('')}</Relationships>`;

const office = (main: string, types: Record<string, string>, parts: Parts) =>
  zip({
    '[Content_Types].xml': `<Types xmlns="${PACKAGE}/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>${Object.entries(
      types,
    )
      .map(
        ([name, type]) =>
          `<Override PartName="/${name}" ContentType="${FORMAT}.${type}+xml"/>`,
      )
      .join('')}</Types>`,
    '_rels/.rels': relations([['officeDocument', main]]),
    ...parts,
  });

type Page = {
  text: string[];
  /** The page lies on its side. */
  sideways?: boolean;
  /** Width of a table on the page, in twentieths of a point. */
  table?: number;
};
type WordOptions = {
  font?: string;
  /** Addresses, each under a paragraph of its own on the first page. */
  links?: string[];
  /** Addresses of pictures that are not in the file. */
  pictures?: string[];
  /** Pictures that are in the file, 200 pt wide and 100 pt high. */
  svgs?: string[];
  /** A bar in this colour in a chart of the same size. */
  chart?: string;
  /** XML after the pages. */
  more?: string;
};

const CHART = 'http://schemas.openxmlformats.org/drawingml/2006/chart';
const chartOf = (color: string) =>
  `<c:chartSpace xmlns:c="${CHART}" xmlns:a="${DRAWING}"><c:chart><c:plotArea><c:barChart><c:barDir val="col"/><c:ser><c:idx val="0"/><c:order val="0"/><c:spPr><a:solidFill><a:srgbClr val="${color}"/></a:solidFill></c:spPr><c:val><c:numRef><c:f>A1:A2</c:f><c:numCache><c:ptCount val="2"/><c:pt idx="0"><c:v>3</c:v></c:pt><c:pt idx="1"><c:v>5</c:v></c:pt></c:numCache></c:numRef></c:val></c:ser><c:axId val="1"/><c:axId val="2"/></c:barChart><c:catAx><c:axId val="1"/><c:crossAx val="2"/></c:catAx><c:valAx><c:axId val="2"/><c:crossAx val="1"/></c:valAx></c:plotArea></c:chart></c:chartSpace>`;

/** A Word file of A4 pages. A link to `#name` leads to the start of page "name", which is a number. */
export function docx(
  pages: Page[] | string,
  {
    font = 'Calibri',
    links = [],
    pictures = [],
    svgs = [],
    chart,
    more = '',
  }: WordOptions = {},
): Buffer {
  const list = typeof pages === 'string' ? [{ text: [pages] }] : pages;
  const run = (text: string) =>
    `<w:r><w:rPr><w:rFonts w:ascii="${font}" w:hAnsi="${font}"/><w:sz w:val="24"/></w:rPr><w:t xml:space="preserve">${xml(text)}</w:t></w:r>`;
  const targets = links.filter((link) => !link.startsWith('#'));
  const linked = links.map((link) => {
    const target = link.startsWith('#')
      ? `w:anchor="page${link.slice(1)}"`
      : `r:id="r${targets.indexOf(link) + 1}"`;
    return `<w:p><w:hyperlink ${target}>${run(`LINK ${link}`)}</w:hyperlink></w:p>`;
  });
  const drawing = (size: string, uri: string, graphic: string) =>
    `<w:p><w:r><w:drawing><wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"><wp:extent ${size}/><wp:docPr id="1" name="p"/><a:graphic xmlns:a="${DRAWING}"><a:graphicData uri="${uri}">${graphic}</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>`;
  const picture = (size: string, blip: string) =>
    drawing(
      size,
      PICTURE,
      `<pic:pic xmlns:pic="${PICTURE}"><pic:nvPicPr><pic:cNvPr id="0" name="p"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip ${blip}/><a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext ${size}/></a:xfrm><a:prstGeom prst="rect"/></pic:spPr></pic:pic>`,
    );
  const parts = [
    ...svgs.map((svg, index): [string, string] => [`media/p${index}.svg`, svg]),
    ...(chart ? [['charts/chart1.xml', chartOf(chart)]] : []),
  ];
  const wide = 'cx="2540000" cy="1270000"';
  const id = (index: number) => targets.length + index + 1;
  const drawings = [
    ...pictures.map((_, index) =>
      picture('cx="900000" cy="900000"', `r:link="r${id(index)}"`),
    ),
    ...parts.map(([name], index) => {
      const own = `r${id(pictures.length + index)}`;
      return name.endsWith('.svg')
        ? picture(wide, `r:embed="${own}"`)
        : drawing(wide, CHART, `<c:chart xmlns:c="${CHART}" r:id="${own}"/>`);
    }),
  ];
  const body = list.map((page: Page, index) => {
    const number = index + 1;
    const [w, h] = page.sideways ? [16838, 11906] : [11906, 16838];
    const setup = `<w:sectPr><w:pgSz w:w="${w}" w:h="${h}"${page.sideways ? ' w:orient="landscape"' : ''}/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="708" w:footer="708" w:gutter="0"/></w:sectPr>`;
    const table = page.table
      ? `<w:tbl><w:tblPr><w:tblW w:w="${page.table}" w:type="dxa"/><w:tblLayout w:type="fixed"/></w:tblPr><w:tblGrid><w:gridCol w:w="${page.table}"/></w:tblGrid><w:tr><w:tc><w:tcPr><w:tcW w:w="${page.table}" w:type="dxa"/><w:shd w:val="clear" w:color="auto" w:fill="DDEEFF"/></w:tcPr><w:p>${run('a wide table')}</w:p></w:tc></w:tr></w:tbl>`
      : '';
    const start = `<w:bookmarkStart w:id="${number}" w:name="page${number}"/><w:bookmarkEnd w:id="${number}"/>`;
    const text = page.text.map(
      (line, at) => `<w:p>${at ? '' : start}${run(line)}</w:p>`,
    );
    const isLast = number === list.length;
    return `${text.join('')}${index ? '' : linked.join('')}${table}${isLast ? `<w:p/>${setup}` : `<w:p><w:pPr>${setup}</w:pPr></w:p>`}`;
  });
  return office(
    'word/document.xml',
    {
      'word/document.xml': 'wordprocessingml.document.main',
      ...(chart && { 'word/charts/chart1.xml': 'drawingml.chart' }),
    },
    {
      'word/document.xml': `<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="${OFFICE}/relationships"><w:body>${drawings.join('')}${body.join('')}${more}</w:body></w:document>`,
      'word/_rels/document.xml.rels': relations([
        ...targets.map((target): Relation => ['hyperlink', target]),
        ...pictures.map((target): Relation => ['image', target]),
        ...parts.map(([name]): Relation => [
          name.endsWith('.svg') ? 'image' : 'chart',
          name,
        ]),
      ]),
      ...Object.fromEntries(
        parts.map(([name, content]) => [`word/${name}`, content]),
      ),
    },
  );
}

type Cell = string | number | { formula: string };

/** A workbook: rows of cells by the name of the sheet. Null is a chart that fills its sheet, here without the chart. */
export function xlsx(sheets: Record<string, Cell[][] | null>): Buffer {
  const names = Object.keys(sheets);
  const type = (index: number) =>
    sheets[names[index]] ? 'worksheet' : 'chartsheet';
  const file = (index: number) => `${type(index)}s/sheet${index + 1}.xml`;
  const cell = (value: Cell) => {
    if (typeof value === 'number') return `<c><v>${value}</v></c>`;
    if (typeof value === 'object') return `<c><f>${xml(value.formula)}</f></c>`;
    return `<c t="inlineStr"><is><t>${xml(value)}</t></is></c>`;
  };
  return office(
    'xl/workbook.xml',
    {
      'xl/workbook.xml': 'spreadsheetml.sheet.main',
      ...Object.fromEntries(
        names.map((_, index) => [
          `xl/${file(index)}`,
          `spreadsheetml.${type(index)}`,
        ]),
      ),
    },
    {
      'xl/workbook.xml': `<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="${OFFICE}/relationships"><sheets>${names
        .map(
          (name, index) =>
            `<sheet name="${xml(name)}" sheetId="${index + 1}" r:id="r${index + 1}"/>`,
        )
        .join('')}</sheets></workbook>`,
      'xl/_rels/workbook.xml.rels': relations(
        names.map((_, index) => [type(index), file(index)]),
      ),
      ...Object.fromEntries(
        Object.values(sheets).map((rows, index) => [
          `xl/${file(index)}`,
          `<${type(index)} xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">${
            rows
              ? `<sheetData>${rows
                  .map((cells) => `<row>${cells.map(cell).join('')}</row>`)
                  .join('')}</sheetData>`
              : '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
          }</${type(index)}>`,
        ]),
      ),
    },
  );
}

/** One line per slide and an optional linked picture on the first slide. */
export function pptx(
  slides: string[],
  { linkedImage }: { linkedImage?: string } = {},
): Buffer {
  const names = `xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="${DRAWING}" xmlns:r="${OFFICE}/relationships"`;
  const group =
    '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>';
  const file = (index: number) => `slides/slide${index + 1}.xml`;
  const picture =
    '<p:pic><p:nvPicPr><p:cNvPr id="3" name="Picture"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr>' +
    '<p:blipFill><a:blip r:link="r1"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>' +
    '<p:spPr><a:xfrm><a:off x="1000000" y="3000000"/><a:ext cx="1200000" cy="1200000"/></a:xfrm>' +
    '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>';
  return office(
    'ppt/presentation.xml',
    {
      'ppt/presentation.xml': 'presentationml.presentation.main',
      ...Object.fromEntries(
        slides.map((_, index) => [
          `ppt/${file(index)}`,
          'presentationml.slide',
        ]),
      ),
    },
    {
      'ppt/presentation.xml': `<p:presentation ${names}><p:sldIdLst>${slides
        .map(
          (_, index) => `<p:sldId id="${256 + index}" r:id="r${index + 1}"/>`,
        )
        .join(
          '',
        )}</p:sldIdLst><p:sldSz cx="12192000" cy="6858000"/></p:presentation>`,
      'ppt/_rels/presentation.xml.rels': relations(
        slides.map((_, index) => ['slide', file(index)]),
      ),
      ...(linkedImage && {
        'ppt/slides/_rels/slide1.xml.rels': relations([['image', linkedImage]]),
      }),
      ...Object.fromEntries(
        slides.map((text, index) => [
          `ppt/${file(index)}`,
          `<p:sld ${names}><p:cSld><p:spTree>${group}<p:sp><p:nvSpPr><p:cNvPr id="2" name="Text"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="1000000" y="1000000"/><a:ext cx="9000000" cy="1500000"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr><p:txBody><a:bodyPr/><a:p><a:r><a:rPr lang="en" sz="4000"><a:latin typeface="Calibri"/></a:rPr><a:t>${xml(text)}</a:t></a:r></a:p></p:txBody></p:sp>${linkedImage && index === 0 ? picture : ''}</p:spTree></p:cSld></p:sld>`,
        ]),
      ),
    },
  );
}

// ---------- PDF

type Picture = {
  filter: 'JPXDecode' | 'JBIG2Decode' | 'CCITTFaxDecode';
  data: string;
};
type PdfPage = {
  text?: string[];
  rotation?: 0 | 90 | 180 | 270;
  /** Where the text starts, in points from the left. */
  left?: number;
  width?: number;
  height?: number;
  /** An address, the number of a page, or a whole action in PDF's own words. */
  links?: (string | number)[];
  picture?: Picture;
};

const inPdf = (text: string) => `(${text.replace(/[\\()]/g, '\\$&')})`;

/** A PDF of A4 pages with text in Helvetica, which it doesn't hold. `extra` goes into its catalog. */
export function pdf(pages: PdfPage[], extra = ''): Buffer {
  const objects: string[] = [
    '', // the catalog and the list of pages, below
    '',
    '<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>',
  ];
  const add = (object: string) => `${objects.push(object)} 0 R`;
  const stream = (data: string, words = '') =>
    add(`<<${words}/Length ${data.length}>>stream\n${data}\nendstream`);
  const numberOf = (index: number) => `${4 + index} 0 R`;
  objects.push(...pages.map(() => ''));
  pages.forEach((page, index) => {
    const { width = 595, height = 842, left = 72, text = [] } = page;
    const lines = text.map((line) => `${inPdf(line)} Tj T*`).join('\n');
    const links = (page.links ?? []).map((link, at) => {
      const y = height - 200 - at * 40;
      const action =
        typeof link === 'number'
          ? `/Dest[${numberOf(link - 1)}/XYZ 0 ${height - 100} 0]`
          : `/A<<${link.startsWith('/') ? link : `/S/URI/URI${inPdf(link)}`}>>`;
      return `<</Type/Annot/Subtype/Link/Rect[72 ${y} 272 ${y + 24}]/Border[0 0 0]${action}>>`;
    });
    const picture =
      page.picture &&
      stream(
        Buffer.from(page.picture.data, 'base64').toString('latin1'),
        `/Type/XObject/Subtype/Image/Width 32/Height 32/Filter/${page.picture.filter}${page.picture.filter === 'JPXDecode' ? '' : '/ColorSpace/DeviceGray/BitsPerComponent 1'}${page.picture.filter === 'CCITTFaxDecode' ? '/DecodeParms<</K -1/Columns 32/Rows 32>>' : ''}`,
      );
    const content = stream(
      `BT /F 12 Tf 14 TL ${left} ${height - 72} Td\n${lines}\nET${picture ? '\nq 200 0 0 200 72 500 cm /P Do Q' : ''}`,
    );
    const rotation = page.rotation ? `/Rotate ${page.rotation}` : '';
    objects[3 + index] =
      `<</Type/Page/Parent 2 0 R/MediaBox[0 0 ${width} ${height}]${rotation}/Resources<</Font<</F 3 0 R>>${picture ? `/XObject<</P ${picture}>>` : ''}>>/Contents ${content}/Annots[${links.join('')}]>>`;
  });
  objects[0] = `<</Type/Catalog/Pages 2 0 R${extra}>>`;
  objects[1] = `<</Type/Pages/Count ${pages.length}/Kids[${pages.map((_, index) => numberOf(index)).join(' ')}]>>`;

  let file = '%PDF-1.7\n';
  const places = objects.map((object, index) => {
    const at = file.length;
    file += `${index + 1} 0 obj\n${object}\nendobj\n`;
    return at;
  });
  const table = places.map(
    (at) => `${String(at).padStart(10, '0')} 00000 n \n`,
  );
  file += `xref\n0 ${places.length + 1}\n0000000000 65535 f \n${table.join('')}trailer<</Size ${places.length + 1}/Root 1 0 R>>\nstartxref\n${file.length}\n%%EOF`;
  return Buffer.from(file, 'latin1');
}

/** A black square in a white one, as a scanner or a camera packs it. */
export const PICTURES: Picture[] = [
  {
    filter: 'JPXDecode',
    data: 'AAAADGpQICANCocKAAAAFGZ0eXBqcDIgAAAAAGpwMiAAAAAtanAyaAAAABZpaGRyAAAAIAAAACAAAQcHAAAAAAAPY29scgEAAAAAABEAAAGQanAyY/9P/1EAKQAAAAAAIAAAACAAAAAAAAAAAAAAACAAAAAgAAAAAAAAAAAAAQcBAf9SAAwAAAABAAAEBAAB/1wABEBA/2QAJQABQ3JlYXRlZCBieSBPcGVuSlBFRyB2ZXJzaW9uIDIuNS40/5AACgAAAAABHgAB/5PfhoYAttkDSS671wug2iHxDPN2t4Yw+cyrr9DjSjXo8CtoIAAAAAwkJf8QIFOAAAAAMJCX8cTAAAAGEhGIEjCQkIDQDCQj3DBhISEBoBhIR7hgwkJCA0AwkI9wwYSEv+YigAAAAAwkIswgYSEhAaAYSEe4YMJCQgNAMJCPcMGEhIQGgGEhHuGDCQl/zEUAAAAAGEhFmEDCQkIDQDCQj3DBhISEBoBhIR7hgwkJCA0AwkI9wwYSEv9MRQAAAAAYSEWYQMJCQgNAMJCPcMGEhIQGgGEhHuGDCQkIDQDCQj3DBhIS/0xFAAAAABhIRZhAwkJCA0AwkI9wwYSEhAaAYSEe4YMJCQgNAMJCPcMGEhL/f//Z',
  },
  {
    filter: 'JBIG2Decode',
    data: 'AAAAADAAAQAAABMAAAAgAAAAIAAAAAAAAAAAAAAAAAAAASYAAQAAACAAAAAgAAAAIAAAAAAAAAAAAAH/MwX///////8f8AEAEA==',
  },
  { filter: 'CCITTFaxDecode', data: '/zMF////////H/ABABA=' },
];
