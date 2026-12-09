import { useCallback, useEffect, useRef, useState } from "react";
import { api, isDemoMode } from "@/lib/api";

interface Persisted {
  enabled: boolean;
  paused: boolean;
}

interface Options<T> {
  storageKey: string;
  /** Initial seed rows (used only in demo mode). Newest first. */
  seed: T[];
  /** Generate the next synthetic row (used only in demo mode). */
  generate: (existing: T[]) => T;
  /** Fetch latest live rows from backend. */
  fetchLatest?: () => Promise<T[]>;
  /** Stable id getter for highlight tracking. */
  getId: (row: T) => string;
  /** Optional SSE event types that trigger an immediate refresh. */
  sseEventTypes?: string[];
  /** ms between poll ticks */
  intervalMs?: number;
  /** how long a row stays "fresh" (highlighted) */
  freshMs?: number;
  /** cap so memory doesn't grow forever */
  maxRows?: number;
  /** Externally-driven pause (e.g. detail panel open). Not persisted. */
  externallyPaused?: boolean;
  /** Fired for every newly-arrived row. */
  onArrive?: (row: T) => void;
}

export interface LiveTail<T> {
  rows: T[];
  freshIds: Set<string>;
  enabled: boolean;
  paused: boolean;
  effectivePaused: boolean;
  buffered: number;
  error: string | null;
  rateSeries: number[];
  setEnabled: (v: boolean) => void;
  setPaused: (v: boolean) => void;
  flush: () => void;
  refreshNow: () => Promise<void>;
}

const RATE_WINDOW_MINS = 6;

function load(key: string): Persisted {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return { enabled: true, paused: false };
    return { enabled: true, paused: false, ...JSON.parse(raw) };
  } catch {
    return { enabled: true, paused: false };
  }
}

function save(key: string, p: Persisted) {
  try {
    localStorage.setItem(key, JSON.stringify(p));
  } catch {
    // ignore storage quota errors
  }
}

export function useLiveTail<T>({
  storageKey,
  seed,
  generate,
  fetchLatest,
  getId,
  sseEventTypes,
  intervalMs = 4000,
  freshMs = 2500,
  maxRows = 500,
  externallyPaused = false,
  onArrive,
}: Options<T>): LiveTail<T> {
  const demo = isDemoMode();
  const persisted = load(storageKey);
  const [enabled, setEnabledRaw] = useState(persisted.enabled);
  const [paused, setPausedRaw] = useState(persisted.paused);
  const [rows, setRows] = useState<T[]>(() => (demo ? seed : []));
  const [freshIds, setFreshIds] = useState<Set<string>>(new Set());
  const [error, setError] = useState<string | null>(null);

  const bufferRef = useRef<T[]>([]);
  const [buffered, setBuffered] = useState(0);

  const arrivalTsRef = useRef<number[]>([]);
  const [rateSeries, setRateSeries] = useState<number[]>(() => Array(RATE_WINDOW_MINS).fill(0));

  const onArriveRef = useRef(onArrive);
  useEffect(() => { onArriveRef.current = onArrive; }, [onArrive]);
  const generateRef = useRef(generate);
  useEffect(() => { generateRef.current = generate; }, [generate]);
  const getIdRef = useRef(getId);
  useEffect(() => { getIdRef.current = getId; }, [getId]);
  const fetchLatestRef = useRef(fetchLatest);
  useEffect(() => { fetchLatestRef.current = fetchLatest; }, [fetchLatest]);

  const effectivePaused = paused || externallyPaused;
  const effectivePausedRef = useRef(effectivePaused);
  useEffect(() => { effectivePausedRef.current = effectivePaused; }, [effectivePaused]);

  const setEnabled = useCallback((v: boolean) => {
    setEnabledRaw(v);
    save(storageKey, { enabled: v, paused });
  }, [storageKey, paused]);

  const setPaused = useCallback((v: boolean) => {
    setPausedRaw(v);
    save(storageKey, { enabled, paused: v });
  }, [storageKey, enabled]);

  useEffect(() => {
    const recompute = () => {
      const now = Date.now();
      const cutoff = now - RATE_WINDOW_MINS * 60_000;
      arrivalTsRef.current = arrivalTsRef.current.filter(t => t >= cutoff);
      const buckets = Array(RATE_WINDOW_MINS).fill(0);
      for (const t of arrivalTsRef.current) {
        const ageMs = now - t;
        const idx = RATE_WINDOW_MINS - 1 - Math.floor(ageMs / 60_000);
        if (idx >= 0 && idx < RATE_WINDOW_MINS) buckets[idx]++;
      }
      setRateSeries(buckets);
    };
    recompute();
    const t = setInterval(recompute, 10_000);
    return () => clearInterval(t);
  }, []);

  const refreshNow = useCallback(async () => {
    if (fetchLatestRef.current && !demo) {
      try {
        const fetched = await fetchLatestRef.current();
        setError(null);
        setRows(current => {
          if (current.length === 0) {
            return fetched.slice(0, maxRows);
          }
          const allExisting = [...bufferRef.current, ...current];
          const knownIds = new Set(allExisting.map(getIdRef.current));
          const fetchedById = new Map(fetched.map(r => [getIdRef.current(r), r]));

          const newRows = fetched.filter(row => !knownIds.has(getIdRef.current(row)));
          newRows.forEach(row => {
            arrivalTsRef.current.push(Date.now());
            try {
              onArriveRef.current?.(row);
            } catch {
              // ignore callback sound errors
            }
          });

          if (effectivePausedRef.current) {
            if (newRows.length > 0) {
              bufferRef.current = [...newRows, ...bufferRef.current];
              setBuffered(bufferRef.current.length);
            }
            return current.map(r => fetchedById.get(getIdRef.current(r)) ?? r);
          }

          if (newRows.length > 0) {
            const newIds = newRows.map(getIdRef.current);
            setFreshIds(prev => {
              const n = new Set(prev);
              newIds.forEach(id => n.add(id));
              return n;
            });
            window.setTimeout(() => {
              setFreshIds(prev => {
                const n = new Set(prev);
                newIds.forEach(id => n.delete(id));
                return n;
              });
            }, freshMs);
          }

          const updatedExisting = current.map(r => fetchedById.get(getIdRef.current(r)) ?? r);
          const merged = [...newRows, ...updatedExisting];
          return merged.length > maxRows ? merged.slice(0, maxRows) : merged;
        });
      } catch (err) {
        const msg = err instanceof Error ? err.message : "Failed to sync live stream";
        setError(msg);
      }
      return;
    }

    if (demo) {
      setRows(current => {
        const visible = [...bufferRef.current, ...current];
        const next = generateRef.current(visible);
        arrivalTsRef.current.push(Date.now());
        try {
          onArriveRef.current?.(next);
        } catch {
          // ignore sound callback errors
        }

        if (effectivePausedRef.current) {
          bufferRef.current = [next, ...bufferRef.current];
          setBuffered(bufferRef.current.length);
          return current;
        }
        const id = getIdRef.current(next);
        setFreshIds(prev => {
          const n = new Set(prev);
          n.add(id);
          return n;
        });
        window.setTimeout(() => {
          setFreshIds(prev => {
            if (!prev.has(id)) return prev;
            const n = new Set(prev);
            n.delete(id);
            return n;
          });
        }, freshMs);
        const merged = [next, ...current];
        return merged.length > maxRows ? merged.slice(0, maxRows) : merged;
      });
    }
  }, [demo, freshMs, maxRows]);

  useEffect(() => {
    void refreshNow();
    if (!enabled) return;
    const t = setInterval(() => {
      void refreshNow();
    }, intervalMs);
    return () => clearInterval(t);
  }, [enabled, intervalMs, refreshNow]);

  useEffect(() => {
    if (!enabled || demo || !sseEventTypes || sseEventTypes.length === 0) return;
    const allowed = new Set(sseEventTypes);
    const unsub = api.subscribeEvents((ev) => {
      const evName = String(ev.type || ev.event || "");
      if (allowed.has(evName) || allowed.has("*")) {
        void refreshNow();
      }
    });
    return unsub;
  }, [enabled, demo, sseEventTypes, refreshNow]);

  const flush = useCallback(() => {
    if (bufferRef.current.length === 0) return;
    const incoming = bufferRef.current;
    bufferRef.current = [];
    setBuffered(0);
    setRows(current => {
      const merged = [...incoming, ...current];
      return merged.length > maxRows ? merged.slice(0, maxRows) : merged;
    });
    const ids = incoming.map(r => getIdRef.current(r));
    setFreshIds(prev => {
      const n = new Set(prev);
      ids.forEach(id => n.add(id));
      return n;
    });
    window.setTimeout(() => {
      setFreshIds(prev => {
        const n = new Set(prev);
        ids.forEach(id => n.delete(id));
        return n;
      });
    }, freshMs);
  }, [freshMs, maxRows]);

  return {
    rows, freshIds, enabled, paused, effectivePaused, buffered,
    error, rateSeries, setEnabled, setPaused, flush, refreshNow,
  };
}
