/**
 * The geometry of a node that draws one row and one source handle per way
 * out (If / Else, Ask a Person), shared so each handle lines up with its row.
 */

/** The height of one way-out row. */
export const ROW_HEIGHT = 18;
/** The height of the tile and title above the first row. */
export const HEADER_HEIGHT = 52;
/** The space below the last row. */
export const PADDING_BOTTOM = 8;

/**
 * Where a way-out handle sits: the middle of its row.
 *
 * Args:
 *   index: The row, from 0.
 *
 * Returns:
 *   The handle's CSS `top`.
 */
export const handleTop = (index: number): string =>
  `${HEADER_HEIGHT + ROW_HEIGHT * index + ROW_HEIGHT / 2}px`;

/**
 * The node's height for its rows.
 *
 * Args:
 *   rows: How many way-out rows it draws.
 *   minRows: The fewest rows it is drawn tall enough for.
 *
 * Returns:
 *   The height in pixels.
 */
export const nodeHeight = (rows: number, minRows = 0): number =>
  HEADER_HEIGHT + Math.max(rows, minRows) * ROW_HEIGHT + PADDING_BOTTOM;
