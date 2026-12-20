/**
 * Strict finite numeric input validation helper for dashboard forms.
 */
export interface NumberValidationOptions {
  required?: boolean;
  min?: number;
  max?: number;
}

export function parseValidatedNumber(
  raw: string,
  label: string,
  options: NumberValidationOptions = {},
): { value: number | null; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) {
    if (options.required) return { value: null, error: `${label} is required.` };
    return { value: null };
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num)) {
    return { value: null, error: `${label} must be a valid finite number.` };
  }
  const minVal = options.min ?? 0;
  const maxVal = options.max ?? 1e12;
  if (num < minVal || num > maxVal) {
    return { value: null, error: `${label} must be between ${minVal} and ${maxVal}.` };
  }
  return { value: num };
}
