/** Placeholder card a tab renders while its first payload has not arrived yet. */
export function LoadingCard({ message }: { message: string }) {
  return (
    <div className="fp-card">
      <p className="fp-muted">{message}</p>
    </div>
  );
}
