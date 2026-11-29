import { Component } from 'react';

/**
 * Top-level render guard. Without it, ANY throw during a child render
 * unmounts the whole React tree -> blank page with zero feedback (this
 * actually shipped once: ciAlt's `.toFixed` on a string blanked the UI).
 * Catches it, shows the error inline, and offers a reset that re-mounts
 * the subtree (state resets, but the page no longer goes dark).
 */
export default class ErrorBoundary extends Component {
  constructor(props) { super(props); this.state = { err: null }; }
  static getDerivedStateFromError(err) { return { err }; }
  componentDidCatch(err, info) { console.error('render crash:', err, info && info.componentStack); }
  render() {
    if (this.state.err) {
      return (
        <div className="empty" style={{ paddingTop: 80 }}>
          <strong>UI render error</strong>
          <pre style={{ whiteSpace: 'pre-wrap' }}>{String(this.state.err && this.state.err.message || this.state.err)}</pre>
          <button className="btn" onClick={() => this.setState({ err: null })}>Retry</button>
        </div>
      );
    }
    return this.props.children;
  }
}
