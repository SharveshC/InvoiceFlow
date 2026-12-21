import { useEffect } from 'react';

const CURRENT_YEAR = new Date().getFullYear();

function NotFound({ onGoHome }) {
  useEffect(() => {
    const prevTitle = document.title;
    document.title = '404 — Page Not Found | InvoiceFlow';

    let metaRobots = document.querySelector('meta[name="robots"]');
    const createdMeta = !metaRobots;
    const prevContent = metaRobots ? metaRobots.getAttribute('content') : null;

    if (!metaRobots) {
      metaRobots = document.createElement('meta');
      metaRobots.setAttribute('name', 'robots');
      document.head.appendChild(metaRobots);
    }
    metaRobots.setAttribute('content', 'noindex, nofollow');

    return () => {
      document.title = prevTitle;
      if (createdMeta && metaRobots.parentNode) {
        metaRobots.parentNode.removeChild(metaRobots);
      } else if (metaRobots && prevContent !== null) {
        metaRobots.setAttribute('content', prevContent);
      }
    };
  }, []);

  return (
    <div className="app-shell">
      <main className="not-found-container">
        <div className="not-found-card card">
          <span className="brand-badge">InvoiceFlow</span>
          <div className="not-found-code">404</div>
          <h1 className="auth-title">Page not found</h1>
          <p className="auth-subtitle">
            The page you&apos;re looking for doesn&apos;t exist or has been moved.
          </p>
          <button
            type="button"
            className="btn-primary not-found-btn"
            onClick={onGoHome}
          >
            Back to InvoiceFlow
          </button>
        </div>
        <footer className="minimal-footer">
          © {CURRENT_YEAR} InvoiceFlow
        </footer>
      </main>
    </div>
  );
}

export default NotFound;
