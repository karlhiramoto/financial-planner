import React from 'react';

export interface FeedbackBannerProps {
  message: string | null;
  variant?: 'info' | 'warning' | 'danger';
  dismissLabel?: string;
  onDismiss?: () => void;
  className?: string;
}

/**
 * Accessible dismissible status/error/warning banner shared across dashboard tabs.
 */
export const FeedbackBanner: React.FC<FeedbackBannerProps> = ({
  message,
  variant = 'info',
  dismissLabel = 'Dismiss message',
  onDismiss,
  className,
}) => {
  if (!message) return null;
  const role = variant === 'danger' ? 'alert' : 'status';
  const variantClass =
    variant === 'danger' ? 'fp-alert--danger' : variant === 'warning' ? 'fp-alert--warn' : '';
  const combined = ['fp-alert', variantClass, onDismiss ? 'fp-alert--row' : '', className ?? '']
    .filter(Boolean)
    .join(' ');
  return (
    <div role={role} className={combined}>
      <span>{message}</span>
      {onDismiss && (
        <button type="button" className="fp-btn fp-btn--xs" aria-label={dismissLabel} onClick={onDismiss}>
          Dismiss
        </button>
      )}
    </div>
  );
};
