/** An element of a workbook's XML, as office-engine reads it. */
export interface XmlElement {
  /** Its name, without the namespace prefix. */
  n: string;
  /** Its attributes. */
  a: Record<string, string | undefined>;
  /** The elements inside it. */
  c: XmlElement[];
  /** Its text. */
  t: string;
}
export declare function digitWidth(font: string, px: number): number;
export declare function normalFont(styles: XmlElement | undefined): {
  index: number;
  digit: number;
};
export declare function defaultColumn(chars: number, digit: number): number;
export declare function sheetWidths<
  T extends { defaultColW: number; digit?: number },
>(sheet: T, workbook: { converted: boolean; styles: { digit?: number } }): T;
export declare function numberDigit(
  drawn: number | undefined,
  families: string,
  px?: number,
): number | undefined;
