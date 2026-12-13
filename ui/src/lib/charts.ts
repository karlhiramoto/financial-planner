/**
 * `itemSorter` for multi-series Recharts `<Legend>` and `<Tooltip>`.
 *
 * Recharts 3 sorts both alphabetically by default, which breaks the match between the
 * labels and the drawn series (e.g. percentile bands, left-to-right bars). A constant
 * key makes its stable sort keep the order the series are declared in. `<Tooltip>` does
 * not accept `null` here, so both components share this function.
 */
export const keepSeriesOrder = (): number => 0;
