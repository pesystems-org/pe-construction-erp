// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { X, Sparkles, Send, CheckCircle2 } from 'lucide-react';
import clsx from 'clsx';
import { apiPost } from '@/shared/lib/api';
import { useToastStore } from '@/stores/useToastStore';
import { useAuthStore } from '@/stores/useAuthStore';

interface Props {
  open: boolean;
  onClose: () => void;
}

export function RequestCustomModuleDialog({ open, onClose }: Props) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const userEmail = useAuthStore((s) => s.userEmail);
  const [title, setTitle] = useState('');
  const [scope, setScope] = useState<'community' | 'private'>('private');
  const [message, setMessage] = useState('');
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (!open) return;
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }
    };
    document.addEventListener('keydown', handler, { capture: true });
    return () => document.removeEventListener('keydown', handler, { capture: true });
  }, [open, onClose]);

  if (!open) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!title.trim() && !message.trim()) return;
    setSubmitting(true);
    try {
      await apiPost('/v1/boq/admin-inbox-submit/', {
        kind: `custom_module_${scope}`,
        title: `Заявка за персонализиран модул: ${title.trim() || 'Нов модул'}`,
        message: `[Тип: ${scope === 'private' ? 'Фирмен / Частен' : 'Общ'}] ${message.trim()}`,
        sender: userEmail || 'operator',
      });
      addToast({
        type: 'success',
        title: 'Заявката е изпратена във Входяща поща на администратора',
        message: 'Съобщението е записано във Входяща поща (/inbox).',
      });
      setTitle('');
      setMessage('');
      onClose();
    } catch (err) {
      addToast({
        type: 'error',
        title: 'Грешка при изпращане',
        message: err instanceof Error ? err.message : 'Опитайте отново.',
      });
    } finally {
      setSubmitting(false);
    }
  };

  const panel = (
    <div
      className="fixed inset-0 z-[1000] flex items-center justify-center p-4 bg-black/50 backdrop-blur-[2px]"
      role="dialog"
      aria-modal="true"
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="relative w-full max-w-lg rounded-2xl bg-surface-primary shadow-2xl border border-border-light p-6 space-y-4"
      >
        <div className="flex items-center justify-between border-b border-border-light pb-3">
          <div className="flex items-center gap-2">
            <Sparkles size={18} className="text-purple-500" />
            <h2 className="text-base font-bold text-content-primary">
              {t('nav.request_custom_module', { defaultValue: 'Заявка за персонализиран модул' })}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-content-tertiary hover:text-content-primary hover:bg-surface-secondary"
          >
            <X size={18} />
          </button>
        </div>

        <p className="text-xs text-content-secondary">
          Вашата заявка се изпраща директно във <strong>Входяща поща на сървъра / администратора (/inbox)</strong>.
        </p>

        <form onSubmit={handleSubmit} className="space-y-3 text-xs">
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => setScope('private')}
              className={clsx(
                'rounded-lg border p-2.5 text-left transition-colors',
                scope === 'private'
                  ? 'border-purple-500 bg-purple-500/10 text-content-primary font-semibold'
                  : 'border-border-light bg-surface-secondary/50 text-content-secondary',
              )}
            >
              Специфичен за нашата фирма
            </button>
            <button
              type="button"
              onClick={() => setScope('community')}
              className={clsx(
                'rounded-lg border p-2.5 text-left transition-colors',
                scope === 'community'
                  ? 'border-oe-blue bg-oe-blue/10 text-content-primary font-semibold'
                  : 'border-border-light bg-surface-secondary/50 text-content-secondary',
              )}
            >
              Общ функционален модул
            </button>
          </div>

          <div>
            <label className="block font-medium text-content-secondary mb-1">Наименование на модула / функцията</label>
            <input
              type="text"
              required
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="напр. Модул за автоматичен ПУСО отчет..."
              className="w-full rounded-lg border border-border-light bg-surface-secondary px-3 py-2 text-sm text-content-primary"
            />
          </div>

          <div>
            <label className="block font-medium text-content-secondary mb-1">Описание на изискванията</label>
            <textarea
              rows={4}
              required
              value={message}
              onChange={(e) => setMessage(e.target.value)}
              placeholder="Опишете какви входни данни, справки или документи трябва да обработва модулът..."
              className="w-full rounded-lg border border-border-light bg-surface-secondary px-3 py-2 text-sm text-content-primary"
            />
          </div>

          <div className="flex items-center justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-border-light px-3 py-1.5 text-xs font-medium text-content-secondary hover:bg-surface-secondary"
            >
              Отказ
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="inline-flex items-center gap-1.5 rounded-lg bg-oe-blue px-4 py-1.5 text-xs font-semibold text-white hover:bg-oe-blue-hover disabled:opacity-50"
            >
              {submitting ? <CheckCircle2 size={14} /> : <Send size={14} />}
              Изпрати до Входяща поща
            </button>
          </div>
        </form>
      </div>
    </div>
  );

  return createPortal(panel, document.body);
}
