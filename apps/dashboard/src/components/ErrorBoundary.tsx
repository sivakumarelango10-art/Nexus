"use client";

import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  name: string;
  children: ReactNode;
  fallback?: (reset: () => void) => ReactNode;
}

interface State {
  error: Error | null;
}

/** One boundary per panel and one for the 3D canvas (MOTION_VFX_STANDARD §6). */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // Kept quiet on purpose: the fallback is the designed UI, not a crash.
    if (process.env.NODE_ENV !== "production") {
      console.warn(`[${this.props.name}] recovered from`, error.message, info.componentStack);
    }
  }

  reset = () => this.setState({ error: null });

  render() {
    if (this.state.error) {
      return this.props.fallback ? this.props.fallback(this.reset) : (
        <div className="panel-fallback" role="alert" data-fallback={this.props.name}>
          <strong>{this.props.name} is unavailable</strong>
          <span>The rest of the command center keeps working.</span>
          <button type="button" className="btn" onClick={this.reset}>Retry</button>
        </div>
      );
    }
    return this.props.children;
  }
}
