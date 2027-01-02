import React from 'react';
import { AlertTriangle } from 'lucide-react';
import { errMsg } from '../../lib/format';

interface ErrorBoundaryProps {
  resetKey: string;
  onReset?: () => void;
  children: React.ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
  message: string;
  prevResetKey: string;
}

/**
 * Catches unexpected render errors inside dashboard tab content so a malformed
 * payload or chart edge case never white-screens the MCP App iframe.
 */
export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = {
      hasError: false,
      message: '',
      prevResetKey: props.resetKey,
    };
  }

  static getDerivedStateFromError(error: unknown): Partial<ErrorBoundaryState> {
    const raw = errMsg(error).trim();
    const sanitized = raw
      .replace(/https?:\/\/[^\s"'<>]+/gi, (m) => {
        try {
          const u = new URL(m);
          return `${u.origin}${u.pathname}`;
        } catch {
          return '[url]';
        }
      })
      .slice(0, 240);
    return {
      hasError: true,
      message: sanitized || 'An unexpected rendering error occurred.',
    };
  }

  static getDerivedStateFromProps(
    props: ErrorBoundaryProps,
    state: ErrorBoundaryState,
  ): Partial<ErrorBoundaryState> | null {
    if (props.resetKey !== state.prevResetKey) {
      return {
        hasError: false,
        message: '',
        prevResetKey: props.resetKey,
      };
    }
    return null;
  }

  private handleReset = () => {
    this.setState({ hasError: false, message: '' });
    this.props.onReset?.();
  };

  render(): React.ReactNode {
    if (this.state.hasError) {
      return (
        <div
          role="alert"
          aria-atomic="true"
          className="fp-card fp-alert fp-alert--danger"
          data-testid="tab-error-boundary"
        >
          <div className="fp-alert-body">
            <AlertTriangle size={14} aria-hidden="true" className="fp-alert-icon" />
            <div>
              <strong>Unable to render this view.</strong>
              <p className="fp-kpi-sub" style={{ margin: '4px 0 0' }}>
                {this.state.message}
              </p>
            </div>
          </div>
          <div>
            <button type="button" className="fp-btn" onClick={this.handleReset}>
              Try Again
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
