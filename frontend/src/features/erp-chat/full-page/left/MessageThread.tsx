// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import { useCallback, useEffect, useLayoutEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import type { ChatMessage } from '../../types';
import MessageBubble from './MessageBubble';
import { ChatScrollPin } from './scrollPin';

interface MessageThreadProps {
  messages: ChatMessage[];
  isStreaming: boolean;
  aiConfigured: boolean | null;
  /** Active conversation — scroll position is remembered per session. */
  sessionId: string | null;
  /** Bumped once per send by useChatFullPage; a send always pulls the
   *  reader to the end with a smooth glide. */
  sendNonce: number;
}

interface TranscriptScrollSpot {
  top: number;
  stick: boolean;
}

// Where the reader left each conversation — survives panel remounts and
// session switches inside the SPA session, like the dock's scroll memory.
const scrollMemory = new Map<string, TranscriptScrollSpot>();
const memoryKey = (sessionId: string | null) => sessionId ?? 'draft';

const SEND_GLIDE_MS = 700;

export default function MessageThread({
  messages,
  isStreaming,
  aiConfigured,
  sessionId,
  sendNonce,
}: MessageThreadProps) {
  const { t } = useTranslation();
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const contentRef = useRef<HTMLDivElement | null>(null);
  // Same follow-the-tail semantics as the dock (FloatingChatPanel), routed
  // through one decision gate: the transcript follows new messages while
  // the reader is at the end, and only an actual scroll-back lets go —
  // growth below the fold or a reflow's transient gap can no longer
  // un-stick it mid-stream.
  const pinRef = useRef<ChatScrollPin | null>(null);
  if (pinRef.current === null) pinRef.current = new ChatScrollPin();
  const transcriptObserverRef = useRef<ResizeObserver | null>(null);
  const snapFrameRef = useRef<number | null>(null);
  const glideTimerRef = useRef<number | null>(null);
  const sessionIdRef = useRef(sessionId);
  const restoreForRef = useRef<string | null | undefined>(sessionId);
  const lastNonceRef = useRef(sendNonce);

  const snapNow = useCallback(() => {
    const el = scrollRef.current;
    if (el && pinRef.current!.stick) el.scrollTop = el.scrollHeight;
  }, []);

  // One scroll owner: every source of change (new chunks, container and
  // content resizes) schedules the same frame-coalesced snap instead of
  // writing scrollTop per event — at most one forced layout per frame
  // during a fast stream.
  const scheduleSnap = useCallback(() => {
    if (snapFrameRef.current !== null) return;
    snapFrameRef.current = window.requestAnimationFrame(() => {
      snapFrameRef.current = null;
      if (glideTimerRef.current !== null) return;
      snapNow();
    });
  }, [snapNow]);

  const saveScrollSpot = useCallback((forSession: string | null) => {
    const el = scrollRef.current;
    if (!el || el.clientHeight === 0) return;
    scrollMemory.set(memoryKey(forSession), {
      top: el.scrollTop,
      stick: pinRef.current!.stick,
    });
  }, []);

  const setTranscriptEl = useCallback(
    (el: HTMLDivElement | null) => {
      scrollRef.current = el;
      transcriptObserverRef.current?.disconnect();
      transcriptObserverRef.current = null;
      if (!el) return;
      pinRef.current!.prime(el.scrollTop);
      if (typeof ResizeObserver === 'undefined') return;
      const observer = new ResizeObserver(scheduleSnap);
      observer.observe(el);
      // The whole content column, not just the first bubble: streamed
      // growth lands in the LAST bubble, and async reflows (proposal
      // cards re-reading status, markdown tables settling) never reach
      // the messages array at all.
      if (contentRef.current) observer.observe(contentRef.current);
      transcriptObserverRef.current = observer;
    },
    [scheduleSnap],
  );

  const onTranscriptScroll = useCallback(() => {
    const el = scrollRef.current;
    // A hidden panel reports no size; it has not been scrolled.
    if (!el || el.clientHeight === 0) return;
    pinRef.current!.observe(el.scrollTop, el.scrollHeight, el.clientHeight);
  }, []);

  // New messages, stream state, a session swap: follow the tail while the
  // reader is at the end — before paint, so the transcript never flashes
  // at the old position. A session change additionally restores where the
  // reader left that conversation.
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const pin = pinRef.current!;
    if (sessionIdRef.current !== sessionId) {
      saveScrollSpot(sessionIdRef.current);
      sessionIdRef.current = sessionId;
      restoreForRef.current = sessionId;
    }
    if (restoreForRef.current !== undefined && restoreForRef.current === sessionId) {
      restoreForRef.current = undefined;
      const saved = scrollMemory.get(memoryKey(sessionId));
      if (saved && messages.length > 0) {
        pin.stick = saved.stick;
        el.scrollTop = saved.top;
      } else {
        pin.stick = true;
        el.scrollTop = el.scrollHeight;
      }
      pin.prime(el.scrollTop);
      return;
    }
    scheduleSnap();
  }, [messages, isStreaming, sessionId, scheduleSnap, saveScrollSpot]);

  // A send always follows its own answer — set deterministically by the
  // hook's nonce (the dock sets the same flag inside its sendMessage).
  // The glide is smooth; instant snaps stay out of its way until it ends.
  useLayoutEffect(() => {
    if (sendNonce === lastNonceRef.current) return;
    lastNonceRef.current = sendNonce;
    const el = scrollRef.current;
    if (!el) return;
    const pin = pinRef.current!;
    pin.followSend();
    pin.prime(el.scrollTop);
    if (glideTimerRef.current !== null) window.clearTimeout(glideTimerRef.current);
    glideTimerRef.current = window.setTimeout(() => {
      glideTimerRef.current = null;
      snapNow();
    }, SEND_GLIDE_MS);
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
  }, [sendNonce, snapNow]);

  // Wherever the reader leaves the page, their spot in the active
  // conversation is kept for the next mount.
  useEffect(
    () => () => {
      saveScrollSpot(sessionIdRef.current);
      if (snapFrameRef.current !== null) window.cancelAnimationFrame(snapFrameRef.current);
      if (glideTimerRef.current !== null) window.clearTimeout(glideTimerRef.current);
    },
    [saveScrollSpot],
  );

  if (messages.length === 0) {
    // Show onboarding card when AI is not configured
    if (aiConfigured === false) {
      return (
        <div
          ref={setTranscriptEl}
          style={{
            flex: 1,
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 24,
            fontFamily: 'var(--chat-font-body)',
            gap: 8,
          }}
        >
          <div
            style={{
              maxWidth: 380,
              padding: '24px 28px',
              borderRadius: 16,
              background: 'var(--chat-surface-1)',
              border: '1px solid var(--chat-border)',
              textAlign: 'center',
            }}
          >
            <div
              style={{
                width: 48,
                height: 48,
                borderRadius: '50%',
                background: 'var(--chat-accent)',
                color: '#ffffff',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                margin: '0 auto 16px',
                fontSize: 22,
              }}
            >
              &#9881;
            </div>
            <div
              style={{
                fontWeight: 700,
                fontSize: 15,
                color: 'var(--chat-text-primary)',
                marginBottom: 8,
              }}
            >
              {t('chat.onboarding_title', { defaultValue: 'AI assistant is not configured yet' })}
            </div>
            <div
              style={{
                fontSize: 13,
                color: 'var(--chat-text-secondary)',
                lineHeight: 1.55,
                marginBottom: 16,
              }}
            >
              {t('chat.onboarding_desc', {
                defaultValue:
                  'Connect your AI provider (Anthropic, OpenAI, or Google) in Settings to enable the chat assistant.',
              })}
            </div>
            <Link
              to="/settings"
              style={{
                display: 'inline-block',
                padding: '10px 20px',
                borderRadius: 'var(--chat-radius)',
                background: 'var(--chat-accent)',
                color: '#ffffff',
                textDecoration: 'none',
                fontWeight: 600,
                fontSize: 13,
              }}
            >
              {t('chat.go_to_settings', { defaultValue: 'Go to Settings' })}
            </Link>
          </div>
        </div>
      );
    }

    return (
      <div
        ref={setTranscriptEl}
        role="status"
        aria-live="polite"
        style={{
          flex: 1,
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          padding: 24,
          color: 'var(--chat-text-tertiary)',
          fontFamily: 'var(--chat-font-body)',
          fontSize: 14,
          gap: 10,
          textAlign: 'center',
        }}
      >
        <span style={{ fontSize: 40, opacity: 0.45 }} aria-hidden="true">&#9672;</span>
        <span style={{ fontWeight: 600, color: 'var(--chat-text-secondary)' }}>
          {t('chat.empty_title', { defaultValue: 'Start a conversation with the ERP AI Assistant' })}
        </span>
        <span style={{ fontSize: 12, maxWidth: 360 }}>
          {t('chat.empty_subtitle', {
            defaultValue:
              'Ask about projects, BOQs, costs, validation - try a suggestion below or type your own question.',
          })}
        </span>
      </div>
    );
  }

  return (
    <div
      ref={setTranscriptEl}
      onScroll={onTranscriptScroll}
      style={{
        flex: 1,
        overflowY: 'auto',
        // Wheel input dies at the transcript's ends instead of chaining
        // into the page behind it.
        overscrollBehavior: 'contain',
        // Native scroll anchoring is a second scrollTop writer: on a
        // width reflow (the right panel opening) it can pull scrollTop
        // down, which the pin would read as the reader scrolling back.
        overflowAnchor: 'none',
        padding: '16px 4px 8px',
      }}
    >
      <div
        ref={contentRef}
        style={{
          display: 'flex',
          flexDirection: 'column',
          gap: 4,
        }}
      >
        {messages.map((msg, idx) => {
          const isLast = idx === messages.length - 1;
          const showCursor = isLast && msg.role === 'assistant' && isStreaming;
          return <MessageBubble key={msg.id} message={msg} isStreaming={showCursor} />;
        })}
        <div />
      </div>
    </div>
  );
}
