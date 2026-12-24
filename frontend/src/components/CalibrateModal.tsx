import React, { useEffect, useState } from 'react';
import { X } from 'lucide-react';
import { apiPost } from '../api';
import { useI18n } from '../i18n';
import { localizeAccountName, localizeBackendError } from '../i18n/backendText';
import { QuotaAccount } from '../types';

interface Props {
  account: QuotaAccount | null;
  onClose: () => void;
  onSaved: () => void;
  isDark: boolean;
}

export const CalibrateModal: React.FC<Props> = ({ account, onClose, onSaved, isDark }) => {
  const { lang, tr } = useI18n();
  const isAntigravity =
    account?.quota_source === 'antigravity_waterline' || Boolean(account?.linked_agents?.includes('antigravity'));
  const [windowName, setWindowName] = useState('5h_rolling');
  const [remainingPct, setRemainingPct] = useState('');
  const [resetsAt, setResetsAt] = useState('');
  const [rawText, setRawText] = useState('');
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState('');

  useEffect(() => {
    if (account?.quota_source === 'antigravity_waterline' || account?.linked_agents?.includes('antigravity')) {
      setWindowName('7d_gemini');
    } else {
      setWindowName('5h_rolling');
    }
    setRemainingPct('');
    setRawText('');
    setResetsAt('');
    setErr('');
  }, [account?.account_id]);

  useEffect(() => {
    if (!account) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [account, onClose]);

  if (!account) return null;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr('');
    setSaving(true);
    try {
      const payload: any = {
        account_id: account.account_id,
        window_name: windowName,
      };
      if (remainingPct.trim() !== '') {
        payload.remaining_percent = Number(remainingPct);
      }
      if (rawText.trim() !== '') {
        payload.raw_usage_text = rawText.trim();
      }
      if (resetsAt.trim() !== '') {
        payload.resets_at = new Date(resetsAt).toISOString();
      }
      await apiPost('api/v1/quotas/calibrate', payload);
      onSaved();
      onClose();
    } catch (ex: any) {
      setErr(ex?.message || '校准失败');
    } finally {
      setSaving(false);
    }
  };

  const displayErr = (msg: string) => {
    if (msg === '校准失败') return tr(msg, 'Calibration failed');
    return localizeBackendError(msg, lang);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-[2px]" onClick={onClose}>
      <div
        className={`max-h-[90dvh] w-full max-w-md overflow-y-auto rounded-xl border p-5 shadow-2xl ${
          isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900'
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between">
          <h3 className="text-base font-semibold">
            {tr('校准剩余额度', 'Calibrate Quota')} · {localizeAccountName(account.display_name, account.account_id, lang)}
          </h3>
          <button type="button" onClick={onClose} aria-label={tr('关闭', 'Close')} className="rounded p-1 hover:bg-slate-800/50">
            <X className="h-4 w-4" />
          </button>
        </div>
        <p className="mt-1 text-xs text-slate-400">
          {isAntigravity
            ? tr(
                '系统已自动同步平台额度；如需手动修正，可填写各额度池剩余比例与重置时间。',
                'Quotas sync automatically; enter remaining % and reset time below to override manually.'
              )
            : tr(
                '可直接填写剩余百分比，或粘贴平台额度说明文本自动识别。',
                'Enter remaining % directly, or paste provider /usage output to auto-parse.'
              )}
        </p>

        <form onSubmit={submit} className="mt-4 space-y-3 text-xs">
          <div>
            <label className="mb-1 block text-slate-400">{tr('额度周期', 'Quota Window')}</label>
            <select
              value={windowName}
              onChange={(e) => setWindowName(e.target.value)}
              className={`w-full rounded-lg border px-2.5 py-2 ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
            >
              {isAntigravity ? (
                <>
                  <option value="7d_gemini">{tr('Gemini 周额度', 'Gemini Weekly Quota')}</option>
                  <option value="7d_claude">{tr('第三方模型周额度（Claude/GPT）', '3P Model Weekly Quota (Claude/GPT)')}</option>
                  <option value="5h_rolling">{tr('Gemini 5小时额度', 'Gemini 5h Quota')}</option>
                </>
              ) : (
                <>
                  <option value="5h_rolling">{tr('5小时额度', '5h Rolling Quota')}</option>
                  <option value="7d_weekly">{tr('7天额度', '7d Weekly Quota')}</option>
                </>
              )}
            </select>
          </div>

          <div>
            <label className="mb-1 block text-slate-400">{tr('剩余额度百分比（0 - 100）', 'Remaining Quota % (0–100)')}</label>
            <input
              type="number"
              step="0.1"
              min="0"
              max="100"
              placeholder={tr('例如 65', 'e.g. 65')}
              value={remainingPct}
              onChange={(e) => setRemainingPct(e.target.value)}
              className={`w-full rounded-lg border px-2.5 py-2 ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
            />
          </div>

          <div>
            <label className="mb-1 block text-slate-400">{tr('或粘贴平台额度说明文本（可选）', 'Or paste /usage quota text (optional)')}</label>
            <textarea
              rows={2}
              placeholder={tr('例如：5h quota: 62.5% remaining', 'e.g. 5h quota: 62.5% remaining')}
              value={rawText}
              onChange={(e) => setRawText(e.target.value)}
              className={`w-full rounded-lg border px-2.5 py-2 ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
            />
          </div>

          <div>
            <label className="mb-1 block text-slate-400">{tr('下次重置时间（可选）', 'Next Reset Time (optional)')}</label>
            <input
              type="datetime-local"
              value={resetsAt}
              onChange={(e) => setResetsAt(e.target.value)}
              className={`w-full rounded-lg border px-2.5 py-2 ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
            />
          </div>

          {err && <div className="text-rose-400">{displayErr(err)}</div>}

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={onClose}
              className={`rounded-lg px-3 py-1.5 ${isDark ? 'bg-slate-800 hover:bg-slate-700' : 'bg-slate-100 hover:bg-slate-200'}`}
            >
              {tr('取消', 'Cancel')}
            </button>
            <button
              type="submit"
              disabled={saving}
              className="rounded-lg bg-indigo-600 px-3.5 py-1.5 font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
            >
              {saving ? tr('保存中...', 'Saving...') : tr('保存校准', 'Save Calibration')}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
