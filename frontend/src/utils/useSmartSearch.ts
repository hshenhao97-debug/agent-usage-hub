import { useCallback, useEffect, useRef, useState } from 'react';
import type React from 'react';

const TRAILING_SEP_RE = /[|｜,，、;；\s]+$/;
const SINGLE_ASCII_RE = /^[a-zA-Z0-9]$/;
const PINYIN_APOSTROPHE_RE = /^[a-z]+(?:'[a-z]*)+$/i;

export function normalizeAutoSearch(raw: string): string {
  return String(raw || '').trim().replace(TRAILING_SEP_RE, '').trim();
}

export function shouldAutoTriggerSearch(normalized: string, blockSingleAscii: boolean): boolean {
  if (!normalized) return true;
  if (blockSingleAscii && SINGLE_ASCII_RE.test(normalized)) return false;
  if (PINYIN_APOSTROPHE_RE.test(normalized)) return false;
  return true;
}

export interface UseSmartSearchOptions {
  debounceMs?: number;
  clearDebounceMs?: number;
  blockSingleAscii?: boolean;
}

/**
 * IME-safe, debounced search input hook:
 * - Never fires mid-IME composition (Chinese/Japanese/Korean pinyin input).
 * - Skips single-ASCII-char and pinyin-apostrophe fragments during auto-debounce.
 * - Pressing Enter or calling commitNow() executes ANY query immediately.
 */
export function useSmartSearch(initialValue = '', options: UseSmartSearchOptions = {}) {
  const debounceMs = options.debounceMs ?? 650;
  const clearDebounceMs = options.clearDebounceMs ?? 220;
  const blockSingleAscii = options.blockSingleAscii ?? true;

  const [draft, setDraft] = useState<string>(initialValue);
  const [committed, setCommitted] = useState<string>(initialValue.trim());
  const [commitTick, setCommitTick] = useState<number>(0);

  const isComposingRef = useRef<boolean>(false);
  const timerRef = useRef<number | null>(null);
  const draftRef = useRef<string>(draft);
  draftRef.current = draft;

  const cancelTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const scheduleAutoCommit = useCallback(
    (nextRaw: string) => {
      cancelTimer();
      const normalized = normalizeAutoSearch(nextRaw);
      if (!shouldAutoTriggerSearch(normalized, blockSingleAscii)) {
        return;
      }
      const delay = normalized === '' ? clearDebounceMs : debounceMs;
      timerRef.current = window.setTimeout(() => {
        timerRef.current = null;
        if (isComposingRef.current) return;
        setCommitted((prev) => (prev === normalized ? prev : normalized));
      }, delay);
    },
    [blockSingleAscii, cancelTimer, clearDebounceMs, debounceMs]
  );

  useEffect(() => () => cancelTimer(), [cancelTimer]);

  const commitNow = useCallback(
    (overrideValue?: string) => {
      cancelTimer();
      isComposingRef.current = false;
      const val = String(overrideValue !== undefined ? overrideValue : draftRef.current).trim();
      setCommitted(val);
      setCommitTick((n) => n + 1);
    },
    [cancelTimer]
  );

  const clear = useCallback(() => {
    cancelTimer();
    isComposingRef.current = false;
    setDraft('');
    setCommitted('');
  }, [cancelTimer]);

  const resetTo = useCallback(
    (value: string) => {
      cancelTimer();
      isComposingRef.current = false;
      const clean = String(value || '');
      setDraft(clean);
      setCommitted(clean.trim());
    },
    [cancelTimer]
  );

  const onChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const next = e.target.value;
      setDraft(next);
      const nativeComposing = Boolean((e.nativeEvent as InputEvent | undefined)?.isComposing);
      if (isComposingRef.current || nativeComposing) {
        cancelTimer();
        return;
      }
      scheduleAutoCommit(next);
    },
    [cancelTimer, scheduleAutoCommit]
  );

  const onCompositionStart = useCallback(() => {
    isComposingRef.current = true;
    cancelTimer();
  }, [cancelTimer]);

  const onCompositionEnd = useCallback(
    (e: React.CompositionEvent<HTMLInputElement>) => {
      isComposingRef.current = false;
      const next = e.currentTarget.value;
      setDraft(next);
      scheduleAutoCommit(next);
    },
    [scheduleAutoCommit]
  );

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLInputElement>) => {
      if (e.key === 'Enter' && !isComposingRef.current && !e.nativeEvent.isComposing) {
        e.preventDefault();
        commitNow(e.currentTarget.value);
      }
    },
    [commitNow]
  );

  const isPending = normalizeAutoSearch(draft) !== committed.trim();

  return {
    draft,
    committed,
    commitTick,
    isPending,
    setDraft,
    commitNow,
    clear,
    resetTo,
    inputProps: {
      value: draft,
      onChange,
      onCompositionStart,
      onCompositionEnd,
      onKeyDown,
    },
  };
}
