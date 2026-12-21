import { createContext, useCallback, useContext, useEffect, useRef, useState, useSyncExternalStore } from 'react';

export const ToastContext = createContext({
  addToast: () => {},
});

export function useToast() {
  return useContext(ToastContext);
}

function subscribeMediaQuery(query, callback) {
  if (typeof window === 'undefined' || !window.matchMedia) {
    return () => {};
  }
  const mql = window.matchMedia(query);
  mql.addEventListener('change', callback);
  return () => mql.removeEventListener('change', callback);
}

function getMediaQuerySnapshot(query, fallback = false) {
  if (typeof window === 'undefined' || !window.matchMedia) {
    return fallback;
  }
  return window.matchMedia(query).matches;
}

export function useReducedMotion() {
  return useSyncExternalStore(
    (cb) => subscribeMediaQuery('(prefers-reduced-motion: reduce)', cb),
    () => getMediaQuerySnapshot('(prefers-reduced-motion: reduce)', false),
    () => false
  );
}

export function useFinePointer() {
  return useSyncExternalStore(
    (cb) => subscribeMediaQuery('(hover: hover) and (pointer: fine)', cb),
    () => getMediaQuerySnapshot('(hover: hover) and (pointer: fine)', false),
    () => false
  );
}

export function useTabPill(containerRef, activeKey) {
  const [pillStyle, setPillStyle] = useState({ left: 0, width: 0, ready: false });

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return undefined;

    const measure = () => {
      const activeEl = container.querySelector('[data-active="true"]');
      if (!activeEl) {
        setPillStyle((prev) => (prev.ready ? { left: 0, width: 0, ready: false } : prev));
        return;
      }
      const nextLeft = activeEl.offsetLeft;
      const nextWidth = activeEl.offsetWidth;
      setPillStyle((prev) =>
        prev.left === nextLeft && prev.width === nextWidth && prev.ready
          ? prev
          : { left: nextLeft, width: nextWidth, ready: true }
      );
    };

    const rafId = window.requestAnimationFrame(measure);
    let observer;
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(measure);
      observer.observe(container);
    }
    window.addEventListener('resize', measure);

    return () => {
      window.cancelAnimationFrame(rafId);
      if (observer) observer.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, [containerRef, activeKey]);

  return pillStyle;
}

export function useCountUp(targetValue, duration = 400) {
  const reducedMotion = useReducedMotion();
  const target = Number.isFinite(Number(targetValue)) ? Number(targetValue) : 0;
  const [displayValue, setDisplayValue] = useState(target);
  const currentRef = useRef(target);

  useEffect(() => {
    if (reducedMotion || duration <= 0) {
      currentRef.current = target;
      const rafSnap = window.requestAnimationFrame(() => setDisplayValue(target));
      return () => window.cancelAnimationFrame(rafSnap);
    }

    let rafId = null;
    const startTime = performance.now();
    const startValue = currentRef.current;

    const tick = (now) => {
      const elapsed = now - startTime;
      const progress = Math.min(elapsed / duration, 1);
      const eased = 1 - Math.pow(1 - progress, 3);
      const nextValue = startValue + (target - startValue) * eased;
      currentRef.current = nextValue;
      setDisplayValue(nextValue);
      if (progress < 1) {
        rafId = window.requestAnimationFrame(tick);
      } else {
        currentRef.current = target;
        setDisplayValue(target);
      }
    };

    rafId = window.requestAnimationFrame(tick);
    return () => {
      if (rafId !== null) window.cancelAnimationFrame(rafId);
    };
  }, [target, duration, reducedMotion]);

  return displayValue;
}

function readPinnedStorage(storageKey) {
  try {
    const raw = window.localStorage.getItem(storageKey);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

export function usePinnedIds(companyId, entityType) {
  const storageKey = companyId
    ? `invoiceflow_pins_v1:${companyId}:${entityType}`
    : null;

  const [pinnedIds, setPinnedIds] = useState(() =>
    storageKey ? readPinnedStorage(storageKey) : []
  );

  useEffect(() => {
    const next = storageKey ? readPinnedStorage(storageKey) : [];
    const rafId = window.requestAnimationFrame(() => setPinnedIds(next));
    return () => window.cancelAnimationFrame(rafId);
  }, [storageKey]);

  const togglePin = useCallback(
    (id) => {
      if (!storageKey) return false;
      let nowPinned = false;
      setPinnedIds((prev) => {
        const exists = prev.includes(id);
        nowPinned = !exists;
        const next = exists ? prev.filter((item) => item !== id) : [...prev, id];
        try {
          window.localStorage.setItem(storageKey, JSON.stringify(next));
        } catch {
          // Ignore storage quota or restricted/incognito storage errors
        }
        return next;
      });
      return nowPinned;
    },
    [storageKey]
  );

  const isPinned = useCallback((id) => pinnedIds.includes(id), [pinnedIds]);

  return { pinnedIds, isPinned, togglePin };
}

export function useGlobalShortcuts({ onSearch, onEscape } = {}) {
  useEffect(() => {
    const handleKeyDown = (e) => {
      if (e.key === 'Escape' && onEscape) {
        onEscape(e);
        return;
      }

      if (e.key === '/' && onSearch && !e.ctrlKey && !e.metaKey && !e.altKey) {
        const target = e.target;
        const tag = target?.tagName?.toLowerCase();
        const isEditable =
          tag === 'input' ||
          tag === 'textarea' ||
          tag === 'select' ||
          Boolean(target?.isContentEditable);
        if (!isEditable) {
          e.preventDefault();
          onSearch(e);
        }
      }
    };

    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onSearch, onEscape]);
}

export function getTriggerOriginVars(event) {
  const fallback = { '--origin-x': '50%', '--origin-y': '50%' };
  const el = event?.currentTarget;
  if (!el || typeof el.getBoundingClientRect !== 'function') {
    return fallback;
  }
  const rect = el.getBoundingClientRect();
  const cx = Math.round(rect.left + rect.width / 2);
  const cy = Math.round(rect.top + rect.height / 2);
  return {
    '--origin-x': `${cx}px`,
    '--origin-y': `${cy}px`,
  };
}
