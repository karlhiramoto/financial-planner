/** Inline status/warning/error message shown at the top of the Connections tab. */
export interface ConnectionsFeedback {
  kind: 'status' | 'warn' | 'error';
  text: string;
}
