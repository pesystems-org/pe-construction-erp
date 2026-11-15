// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import { useTranslation } from 'react-i18next';
import type { DataPanelEntry } from '../../types';
import ToolBadge from './ToolBadge';
import PanelHistoryBar from './PanelHistoryBar';
import DataPanelRouter from './DataPanelRouter';

interface DataRightPanelProps {
  entries: DataPanelEntry[];
  activeIndex: number;
  onSelectIndex: (idx: number) => void;
}

export default function DataRightPanel({
  entries,
  activeIndex,
  onSelectIndex,
}: DataRightPanelProps) {
  const { t } = useTranslation();
  const active = activeIndex >= 0 && activeIndex < entries.length ? entries[activeIndex] : null;

  return (
    <div
      style={{
        display: 'flex',
        flexDirection: 'column',
        height: '100%',
        background: 'var(--chat-bg)',
        fontFamily: 'var(--chat-font-body)',
        color: 'var(--chat-text-primary)',
      }}
    >
      {active && (
        <>
          <ToolBadge toolName={active.toolName} summary={active.summary} />
          <PanelHistoryBar entries={entries} activeIndex={activeIndex} onSelect={onSelectIndex} />
        </>
      )}

      <div style={{ flex: 1, overflow: 'hidden' }}>
        {active ? (
          <DataPanelRouter renderer={active.renderer} data={active.data} />
        ) : (
          <div
            style={{
              height: '100%',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              padding: 24,
              color: 'var(--chat-text-tertiary)',
              fontSize: 13,
              fontFamily: 'var(--chat-font-body)',
              textAlign: 'center',
            }}
          >
            {t('chat.results_placeholder', {
              defaultValue: 'Tool results will render here — tables, charts and matrices from the assistant.',
            })}
          </div>
        )}
      </div>
    </div>
  );
}
