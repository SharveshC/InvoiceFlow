import { useCallback, useEffect, useRef, useState } from 'react';
import { ToastContext, useFinePointer, useReducedMotion, useTabPill, useToast } from '../utils/motion';

/* ============================================================================
   Toast Notification Stack
   ========================================================================== */

export function ToastProvider({ children }) {
  const [toasts, setToasts] = useState([]);
  const timersRef = useRef(new Map());

  const dismissToast = useCallback((id) => {
    const timer = timersRef.current.get(id);
    if (timer) {
      clearTimeout(timer);
      timersRef.current.delete(id);
    }
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const addToast = useCallback(
    (message, variant = 'info', duration = 3200) => {
      if (!message) return;
      const id = `${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
      setToasts((prev) => [...prev.slice(-3), { id, message, variant }]);
      const timer = setTimeout(() => {
        timersRef.current.delete(id);
        setToasts((prev) => prev.filter((t) => t.id !== id));
      }, duration);
      timersRef.current.set(id, timer);
    },
    []
  );

  useEffect(() => {
    const map = timersRef.current;
    return () => {
      map.forEach((timer) => clearTimeout(timer));
      map.clear();
    };
  }, []);

  return (
    <ToastContext.Provider value={{ addToast }}>
      {children}
      {toasts.length > 0 && (
        <div className="toast-stack" role="region" aria-label="Notifications" aria-live="polite">
          {toasts.map((toast) => (
            <div key={toast.id} className={`toast-item toast-${toast.variant}`}>
              <span>{toast.message}</span>
              <button
                type="button"
                className="toast-close"
                aria-label="Dismiss notification"
                onClick={() => dismissToast(toast.id)}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}
    </ToastContext.Provider>
  );
}

/* ============================================================================
   Tab Pill Glide Wrapper
   ========================================================================== */

export function TabPillContainer({ activeKey, className = '', role, ariaLabel, children }) {
  const containerRef = useRef(null);
  const pill = useTabPill(containerRef, activeKey);

  return (
    <div ref={containerRef} className={`tab-pill-track ${className}`} role={role} aria-label={ariaLabel}>
      {pill.ready && (
        <span
          className="tab-pill-indicator"
          aria-hidden="true"
          style={{
            width: `${pill.width}px`,
            transform: `translate3d(${pill.left}px, 0, 0)`,
          }}
        />
      )}
      {children}
    </div>
  );
}

/* ============================================================================
   Magnetic Button (Disabled on touch / reduced motion)
   ========================================================================== */

export function MagneticButton({
  children,
  className = '',
  disabled = false,
  strength = 5,
  style,
  onPointerMove,
  onPointerLeave,
  ...rest
}) {
  const reducedMotion = useReducedMotion();
  const finePointer = useFinePointer();
  const [offset, setOffset] = useState({ x: 0, y: 0 });
  const canMagnetize = finePointer && !reducedMotion && !disabled;

  const handleMove = (e) => {
    if (canMagnetize) {
      const rect = e.currentTarget.getBoundingClientRect();
      const relX = (e.clientX - (rect.left + rect.width / 2)) / (rect.width / 2 || 1);
      const relY = (e.clientY - (rect.top + rect.height / 2)) / (rect.height / 2 || 1);
      setOffset({
        x: Math.max(-strength, Math.min(strength, relX * strength)),
        y: Math.max(-strength, Math.min(strength, relY * strength)),
      });
    }
    if (onPointerMove) onPointerMove(e);
  };

  const handleLeave = (e) => {
    if (offset.x !== 0 || offset.y !== 0) {
      setOffset({ x: 0, y: 0 });
    }
    if (onPointerLeave) onPointerLeave(e);
  };

  return (
    <button
      {...rest}
      disabled={disabled}
      className={`magnetic-btn ${className}`}
      onPointerMove={handleMove}
      onPointerLeave={handleLeave}
      style={{
        ...style,
        transform: canMagnetize
          ? `translate3d(${offset.x.toFixed(2)}px, ${offset.y.toFixed(2)}px, 0)`
          : undefined,
      }}
    >
      {children}
    </button>
  );
}

/* ============================================================================
   Status Button (idle -> loading -> brief checkmark / error shake)
   ========================================================================== */

export function StatusButton({
  status = 'idle',
  loadingText = 'Working...',
  successText = 'Done',
  className = '',
  children,
  disabled = false,
  ...rest
}) {
  const isBusy = status === 'loading';
  const isSuccess = status === 'success';
  const isError = status === 'error';

  return (
    <MagneticButton
      {...rest}
      disabled={disabled || isBusy}
      className={`status-btn ${isSuccess ? 'is-success' : ''} ${isError ? 'is-error' : ''} ${className}`}
    >
      {isBusy ? (
        <span className="status-btn-inner">
          <span className="status-spinner" aria-hidden="true" />
          <span>{loadingText}</span>
        </span>
      ) : isSuccess ? (
        <span className="status-btn-inner">
          <span aria-hidden="true">✓</span>
          <span>{successText}</span>
        </span>
      ) : (
        children
      )}
    </MagneticButton>
  );
}

/* ============================================================================
   Hold-to-Confirm Destructive Button (850ms press-and-hold)
   ========================================================================== */

export function HoldToConfirmButton({
  onConfirm,
  children,
  holdingLabel = 'Hold...',
  className = '',
  disabled = false,
  duration = 850,
  ariaLabel,
  title = 'Press and hold to confirm',
}) {
  const [holding, setHolding] = useState(false);
  const timerRef = useRef(null);
  const completedRef = useRef(false);

  const cancelHold = useCallback(() => {
    if (timerRef.current) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    setHolding(false);
  }, []);

  const startHold = useCallback(() => {
    if (disabled || timerRef.current) return;
    completedRef.current = false;
    setHolding(true);
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      completedRef.current = true;
      setHolding(false);
      onConfirm();
    }, duration);
  }, [disabled, duration, onConfirm]);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  const handleKeyDown = (e) => {
    if ((e.key === ' ' || e.key === 'Enter') && !e.repeat) {
      e.preventDefault();
      startHold();
    }
  };

  const handleKeyUp = (e) => {
    if (e.key === ' ' || e.key === 'Enter') {
      e.preventDefault();
      if (!completedRef.current) cancelHold();
    }
  };

  return (
    <button
      type="button"
      disabled={disabled}
      aria-label={ariaLabel || title}
      title={title}
      className={`hold-confirm-btn ${holding ? 'is-holding' : ''} ${className}`}
      style={{ '--hold-duration': `${duration}ms` }}
      onPointerDown={startHold}
      onPointerUp={cancelHold}
      onPointerLeave={cancelHold}
      onPointerCancel={cancelHold}
      onBlur={cancelHold}
      onKeyDown={handleKeyDown}
      onKeyUp={handleKeyUp}
      onContextMenu={(e) => e.preventDefault()}
    >
      <span className="hold-confirm-fill" aria-hidden="true" />
      <span className="hold-confirm-label">{holding ? holdingLabel : children}</span>
    </button>
  );
}

/* ============================================================================
   Velocity 3D Tilt Card (KPI / summary cards only, never data tables)
   ========================================================================== */

export function TiltCard({ children, className = '', maxDeg = 5, style, onClick }) {
  const reducedMotion = useReducedMotion();
  const finePointer = useFinePointer();
  const [tilt, setTilt] = useState({ rx: 0, ry: 0, active: false });
  const canTilt = finePointer && !reducedMotion;

  const handleMove = (e) => {
    if (!canTilt) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const px = (e.clientX - rect.left) / (rect.width || 1) - 0.5;
    const py = (e.clientY - rect.top) / (rect.height || 1) - 0.5;
    setTilt({
      rx: Number((-py * maxDeg * 2).toFixed(2)),
      ry: Number((px * maxDeg * 2).toFixed(2)),
      active: true,
    });
  };

  const handleLeave = () => {
    if (tilt.active) setTilt({ rx: 0, ry: 0, active: false });
  };

  return (
    <div
      className={`tilt-card ${className}`}
      onClick={onClick}
      onPointerMove={handleMove}
      onPointerLeave={handleLeave}
      style={{
        ...style,
        transform:
          canTilt && tilt.active
            ? `perspective(900px) rotateX(${tilt.rx}deg) rotateY(${tilt.ry}deg)`
            : undefined,
      }}
    >
      {children}
    </div>
  );
}

/* ============================================================================
   Shimmer Skeletons
   ========================================================================== */

export function SkeletonBlock({ height = 16, width = '100%', className = '', style }) {
  return (
    <div
      className={`skeleton-shimmer ${className}`}
      aria-hidden="true"
      style={{ height, width, ...style }}
    />
  );
}

export function SkeletonRows({ rows = 4, height = 44 }) {
  return (
    <div className="skeleton-stack" aria-busy="true" aria-label="Loading content">
      {Array.from({ length: rows }).map((_, idx) => (
        <SkeletonBlock key={idx} height={height} />
      ))}
    </div>
  );
}

export function ModuleSkeletonFallback() {
  return (
    <div className="card skeleton-module" aria-busy="true" aria-label="Loading module">
      <div className="skeleton-header-row">
        <SkeletonBlock height={24} width="220px" />
        <SkeletonBlock height={34} width="140px" />
      </div>
      <div className="skeleton-kpi-grid">
        <SkeletonBlock height={88} />
        <SkeletonBlock height={88} />
        <SkeletonBlock height={88} />
      </div>
      <SkeletonRows rows={4} height={42} />
    </div>
  );
}

/* ============================================================================
   Copy-to-Clipboard Button
   ========================================================================== */

export function CopyButton({ value, label = 'Copy', className = '' }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef(null);
  const { addToast } = useToast();

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  const handleCopy = async (e) => {
    e.stopPropagation();
    if (!value) return;
    try {
      await navigator.clipboard.writeText(String(value));
      setCopied(true);
      addToast(`Copied ${value}`, 'success', 2000);
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => setCopied(false), 1200);
    } catch {
      addToast('Unable to copy to clipboard.', 'error', 2200);
    }
  };

  return (
    <button
      type="button"
      className={`copy-micro-btn ${copied ? 'is-copied' : ''} ${className}`}
      aria-label={copied ? 'Copied' : label}
      title={copied ? 'Copied' : label}
      onClick={handleCopy}
    >
      {copied ? (
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <polyline points="20 6 9 17 4 12" />
        </svg>
      ) : (
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
          <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
        </svg>
      )}
    </button>
  );
}

/* ============================================================================
   Liquid Heart / Pin Button
   ========================================================================== */

export function LiquidPinButton({ pinned, onToggle, label = 'Pin item' }) {
  const [bursting, setBursting] = useState(false);
  const timerRef = useRef(null);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  const handleClick = (e) => {
    e.stopPropagation();
    const nowPinned = onToggle();
    if (nowPinned) {
      setBursting(true);
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => setBursting(false), 380);
    }
  };

  return (
    <button
      type="button"
      className={`liquid-heart-btn ${pinned ? 'is-pinned' : ''} ${bursting ? 'is-bursting' : ''}`}
      aria-label={pinned ? `Unpin ${label}` : `Pin ${label}`}
      aria-pressed={pinned}
      title={pinned ? 'Unpin' : 'Pin'}
      onClick={handleClick}
    >
      <svg className="liquid-heart-svg" width="15" height="15" viewBox="0 0 24 24" aria-hidden="true">
        <path
          className="liquid-heart-outline"
          d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"
        />
      </svg>
      <span className="liquid-heart-burst" aria-hidden="true">
        <i /><i /><i /><i /><i /><i />
      </span>
    </button>
  );
}
