import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';

export type Lang = 'en' | 'zh';

const STORAGE_KEY = 'usage_hub_lang';

function parseLang(raw: string | null | undefined): Lang | null {
  const s = (raw || '').trim().toLowerCase();
  if (s === 'en' || s.startsWith('en-') || s.startsWith('en_')) return 'en';
  if (s === 'zh' || s.startsWith('zh-') || s.startsWith('zh_')) return 'zh';
  return null;
}

export function detectInitialLang(): Lang {
  if (typeof window === 'undefined') return 'en';
  try {
    const params = new URLSearchParams(window.location.search);
    const fromQuery = parseLang(params.get('lang'));
    if (fromQuery) return fromQuery;
  } catch {
    // ignore URL parse issues
  }
  try {
    const saved = parseLang(localStorage.getItem(STORAGE_KEY));
    if (saved) return saved;
  } catch {
    // ignore storage restrictions
  }
  try {
    const nav = parseLang(navigator.language || (navigator.languages && navigator.languages[0]));
    if (nav) return nav;
  } catch {
    // ignore
  }
  return 'en';
}

let _currentLang: Lang = detectInitialLang();

export function getLang(): Lang {
  return _currentLang;
}

export function syncCurrentLang(lang: Lang): void {
  _currentLang = lang;
}

export function interpolate(template: string, vars?: Record<string, string | number>): string {
  if (!vars) return template;
  return template.replace(/\{([a-zA-Z0-9_]+)\}/g, (match, key) =>
    Object.prototype.hasOwnProperty.call(vars, key) ? String(vars[key]) : match
  );
}

export function trStatic(zh: string, en: string, vars?: Record<string, string | number>): string {
  return interpolate(_currentLang === 'en' ? en : zh, vars);
}

export interface I18nContextValue {
  lang: Lang;
  isZh: boolean;
  isEn: boolean;
  setLang: (next: Lang) => void;
  toggleLang: () => void;
  tr: (zh: string, en: string, vars?: Record<string, string | number>) => string;
}

const I18nContext = createContext<I18nContextValue>({
  lang: _currentLang,
  isZh: _currentLang === 'zh',
  isEn: _currentLang === 'en',
  setLang: () => {},
  toggleLang: () => {},
  tr: trStatic,
});

export const I18nProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [lang, setLangState] = useState<Lang>(() => {
    const initial = detectInitialLang();
    _currentLang = initial;
    return initial;
  });

  // Synchronously update module-level locale before rendering children so helpers in
  // format.ts / backendText.ts always match the active React render pass.
  _currentLang = lang;

  useEffect(() => {
    document.documentElement.lang = lang === 'en' ? 'en' : 'zh-CN';
    document.title =
      lang === 'en'
        ? 'Agent Usage Hub · Multi-Agent Usage & Cost Dashboard'
        : 'Agent Usage Hub · 多 Agent 实时用量看板';
  }, [lang]);

  const setLang = useCallback((next: Lang) => {
    _currentLang = next;
    setLangState(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // ignore storage restrictions
    }
    try {
      const url = new URL(window.location.href);
      if (url.searchParams.has('lang')) {
        url.searchParams.set('lang', next);
        window.history.replaceState(null, '', url.toString());
      }
    } catch {
      // ignore history errors
    }
  }, []);

  const toggleLang = useCallback(() => {
    setLang(_currentLang === 'en' ? 'zh' : 'en');
  }, [setLang]);

  const tr = useCallback(
    (zh: string, en: string, vars?: Record<string, string | number>) =>
      interpolate(lang === 'en' ? en : zh, vars),
    [lang]
  );

  const value = useMemo<I18nContextValue>(
    () => ({
      lang,
      isZh: lang === 'zh',
      isEn: lang === 'en',
      setLang,
      toggleLang,
      tr,
    }),
    [lang, setLang, toggleLang, tr]
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
};

export function useI18n(): I18nContextValue {
  return useContext(I18nContext);
}
