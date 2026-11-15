// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import { useCallback, useEffect, useRef, useState } from 'react';
import { Group, Panel, Separator } from 'react-resizable-panels';
import type { Layout, LayoutChangedMeta, PanelImperativeHandle } from 'react-resizable-panels';
import './chat-tokens.css';
import { useChatFullPage } from './useChatFullPage';
import ChatLeftPanel from './left/ChatLeftPanel';
import DataRightPanel from './right/DataRightPanel';
import AIConfigBanner from './AIConfigBanner';
import { useThemeStore } from '@/stores/useThemeStore';

const PANEL_STORAGE_KEY = 'chat-panel-sizes';

function loadSavedLayout(): Layout | undefined {
  try {
    const raw = localStorage.getItem(PANEL_STORAGE_KEY);
    if (!raw) return undefined;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Layout;
    }
    return undefined;
  } catch {
    return undefined;
  }
}

const LEFT_PANEL_ID = 'chat-left';
const RIGHT_PANEL_ID = 'chat-right';

export default function ChatFullPage() {
  const {
    messages,
    isStreaming,
    sessionId,
    suggestions,
    dataPanelEntries,
    activePanelIndex,
    aiConfigured,
    sessions,
    sessionsTotal,
    sessionsLoading,
    loadingSessionId,
    sendMessage,
    clearChat,
    setActivePanelIndex,
    loadSession,
    removeSession,
    sendNonce,
  } = useChatFullPage();

  // Mirror the site-wide theme so /chat respects light/dark preference.
  const resolvedTheme = useThemeStore((s) => s.resolved);

  const [savedLayout] = useState<Layout | undefined>(() => loadSavedLayout());

  // Dedicated chat hub: with no tool results the right panel collapses
  // to zero so the conversation takes the full width, and expands once on
  // the empty->non-empty transition when a tool produces something to
  // render. It expands ONLY on that transition — a reader who dragged the
  // panel shut mid-stream keeps it shut; every later tool result used to
  // re-open it under them. And once the separator has been touched by
  // hand, the effect stops driving the panels at all: user intent
  // outranks automation for the rest of this mount.
  const rightPanelRef = useRef<PanelImperativeHandle>(null);
  const userSizedPanelsRef = useRef(false);
  const prevEntryCountRef = useRef(0);
  useEffect(() => {
    const panel = rightPanelRef.current;
    const count = dataPanelEntries.length;
    const prev = prevEntryCountRef.current;
    prevEntryCountRef.current = count;
    if (!panel || userSizedPanelsRef.current) return;
    if (count === 0) {
      if (!panel.isCollapsed()) panel.collapse();
    } else if (prev === 0) {
      panel.expand();
    }
  }, [dataPanelEntries.length]);

  const handleLayoutChanged = useCallback((layout: Layout, meta: LayoutChangedMeta) => {
    if (meta.isUserInteraction) userSizedPanelsRef.current = true;
    try {
      localStorage.setItem(PANEL_STORAGE_KEY, JSON.stringify(layout));
    } catch {
      // Ignore storage errors
    }
  }, []);

  return (
    <div
      className="-mx-4 sm:-mx-7 -mt-6 -mb-4 border-l border-border-light"
      data-chat-theme={resolvedTheme}
      style={{
        // Fill exactly what the app shell leaves under the header: the
        // header is --oe-header-height (52px), not 56, and main's bottom
        // padding is pb-4 — the old magic numbers left a sliver of page
        // backdrop under the chat and over-cancelled the padding by 8px.
        height: 'calc(100dvh - var(--oe-header-height, 52px))',
        display: 'flex',
        flexDirection: 'column',
        background: 'var(--chat-bg)',
        color: 'var(--chat-text-primary)',
        overflow: 'hidden',
      }}
    >
      {/* The redundant chat-specific top bar ("ERP AI Assistant" + back +
          clear) was removed in v1.3.29 — the app's main layout already
          provides a header, so the chat bar duplicated UI and didn't
          match the rest of the site. Clear chat now lives in the input
          bar (left panel). */}
      <AIConfigBanner />

      <div style={{ flex: 1, overflow: 'hidden' }}>
        <Group
          orientation="horizontal"
          onLayoutChanged={handleLayoutChanged}
          defaultLayout={savedLayout}
        >
          <Panel
            id={LEFT_PANEL_ID}
            defaultSize="46%"
            minSize="28%"
            maxSize={dataPanelEntries.length === 0 ? '100%' : '65%'}
          >
            <ChatLeftPanel
              messages={messages}
              isStreaming={isStreaming}
              suggestions={suggestions}
              onSend={sendMessage}
              onClear={clearChat}
              aiConfigured={aiConfigured}
              sessions={sessions}
              sessionsTotal={sessionsTotal}
              sessionsLoading={sessionsLoading}
              loadingSessionId={loadingSessionId}
              activeSessionId={sessionId}
              sendNonce={sendNonce}
              onLoadSession={(id) => void loadSession(id)}
              onDeleteSession={(id) => void removeSession(id)}
            />
          </Panel>

          <Separator
            style={{
              width: 4,
              background: 'var(--chat-border)',
              cursor: 'col-resize',
              transition: 'background 0.15s',
            }}
          />

          <Panel
            id={RIGHT_PANEL_ID}
            defaultSize="54%"
            minSize="35%"
            collapsible
            collapsedSize={0}
            panelRef={rightPanelRef}
          >
            <DataRightPanel
              entries={dataPanelEntries}
              activeIndex={activePanelIndex}
              onSelectIndex={setActivePanelIndex}
            />
          </Panel>
        </Group>
      </div>
    </div>
  );
}
