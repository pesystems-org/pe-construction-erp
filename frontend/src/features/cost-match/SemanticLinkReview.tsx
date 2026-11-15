import { useTranslation } from 'react-i18next';
import type { SemanticChoice, SemanticLink } from './api';

export function SemanticLinkReview({ links, choices, onChange, disabled, previouslyConfirmed = [] }: {
  links: SemanticLink[];
  choices: SemanticChoice[];
  onChange: (choices: SemanticChoice[]) => void;
  disabled: boolean;
  previouslyConfirmed?: string[];
}) {
  const { t } = useTranslation();
  if (!links.length) return null;
  function choose(id: string, verdict: SemanticChoice['verdict']) {
    const remaining = choices.filter((choice) => choice.link_id !== id);
    onChange(choices.some((choice) => choice.link_id === id && choice.verdict === verdict)
      ? remaining : [...remaining, { link_id: id, verdict }]);
  }
  const sameLabel = t('cost_match.semantic_same', { defaultValue: 'same' });
  const differentLabel = t('cost_match.semantic_different', { defaultValue: 'Different' });
  return <fieldset disabled={disabled} className="mt-3 space-y-1.5 border-t border-border pt-3">
    <legend className="text-sm font-medium text-content-primary">
      {t('cost_match.semantic_legend', { defaultValue: 'Which word-pair holds?' })}
    </legend>
    <p className="text-sm text-content-tertiary">
      {t('cost_match.semantic_hint', {
        defaultValue: 'Click a word pair to rule it "same" or "Different". Only the chosen links are stored with the ruling - never every word and never the price. Clicking again clears the choice.',
      })}
    </p>
    {links.map((link) => {
      const verdict = choices.find((choice) => choice.link_id === link.id)?.verdict;
      return <div key={link.id} className="flex flex-wrap items-center gap-1.5 text-sm">
        <span className="text-content-secondary">{link.label}:</span>
        {previouslyConfirmed.includes(link.id) && <span className="text-semantic-success">
          {t('cost_match.semantic_confirmed', { defaultValue: 'Ruled same before' })}
        </span>}
        <button type="button" aria-pressed={verdict === 'same'}
          aria-label={`${link.label}: ${link.query} ↔ ${link.candidate} — ${sameLabel}`}
          onClick={() => choose(link.id, 'same')}
          className={`rounded border px-2.5 py-1.5 disabled:opacity-50 ${verdict === 'same'
            ? 'border-semantic-success bg-semantic-success-bg' : 'border-border bg-surface-primary'}`}>
          {link.query} ↔ {link.candidate}{verdict === 'same' ? ` — ${sameLabel}` : ''}
        </button>
        <button type="button" aria-pressed={verdict === 'different'}
          aria-label={`${link.label}: ${differentLabel}`} onClick={() => choose(link.id, 'different')}
          className={`rounded border px-2.5 py-1.5 disabled:opacity-50 ${verdict === 'different'
            ? 'border-semantic-error bg-semantic-error-bg' : 'border-border'}`}>{differentLabel}</button>
      </div>;
    })}
    {choices.some((choice) => choice.verdict === 'different') && <p role="status" className="text-sm text-content-secondary">
      {t('cost_match.semantic_diff_note', {
        defaultValue: 'A difference is recorded with the ruling. If the item does not fit at all, pick another or reject the line.',
      })}
    </p>}
  </fieldset>;
}
