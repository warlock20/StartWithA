import { useState, useEffect, useRef } from 'react';
import { displayState, isHeld, isPending } from './rowState';

/**
 * FocusMode — single-company decision view with UP NEXT sidebar.
 *
 * Two-column layout: main decision card (left) and a scrollable
 * queue of upcoming companies (right). Supports keyboard shortcuts
 * I (Inbox), K (Kill), S (Skip).
 *
 * This is the default view, so the row's derived `state` has to reach it for
 * the same reason it reaches the table — and the rule that a held company is
 * not a kill candidate binds both the Kill button and the K shortcut, since
 * each is a way of offering one.
 *
 * Props:
 *   companies: Array<{ id, company_name, ticker, isin, sector_label, market_cap, exchange, decision, state }>
 *   onOpenInbox: (companyId, companyName) => void — opens the thesis dialog; the I key and Inbox button use it
 *   onOpenKill: (companyId, companyName) => void
 *   disabled: boolean — when true, keyboard shortcuts are suppressed (e.g. modal open)
 *   isAdmin: boolean — whether the current user may enter an ISIN
 *   onSaveIsin: (companyId, rawIsin) => void
 */
export function FocusMode({ companies, onOpenInbox, onOpenKill, disabled, isAdmin, onSaveIsin }) {
  var [skippedIds, setSkippedIds] = useState([]);
  var stateRef = useRef({});

  // Pending = not decided here, and not killed elsewhere (see isPending)
  var pending = companies.filter(isPending);

  // Available = pending minus temporarily skipped
  var available = pending.filter(function (c) {
    return skippedIds.indexOf(c.id) === -1;
  });

  // Reset skips when all pending have been skipped
  useEffect(function () {
    if (available.length === 0 && pending.length > 0) {
      setSkippedIds([]);
    }
  }, [available.length, pending.length]);

  var current = available[0] || null;
  var currentIndex = current ? companies.indexOf(current) : -1;
  var upNext = available.slice(1, 8);
  var currentState = displayState(current);
  // A held company is not a kill candidate. The button and the K shortcut are
  // the same offer, so one flag gates both.
  var canKill = current ? !isHeld(current) : false;

  // Keep refs current for the stable keyboard handler
  stateRef.current = {
    current: current,
    canKill: canKill,
    onOpenInbox: onOpenInbox,
    onOpenKill: onOpenKill,
    disabled: disabled,
  };

  // Keyboard shortcuts (registered once, reads latest state via ref)
  useEffect(function () {
    function handleKeyDown(e) {
      var s = stateRef.current;
      if (s.disabled) return;
      if (
        e.target.tagName === 'INPUT' ||
        e.target.tagName === 'TEXTAREA' ||
        e.target.tagName === 'SELECT'
      )
        return;
      if (!s.current) return;

      var key = e.key.toLowerCase();
      if (key === 'i') {
        e.preventDefault();
        s.onOpenInbox(s.current.id, s.current.company_name);
      } else if (key === 'k') {
        // Not preventDefault'd when the row is held: there is no Kill button
        // on screen either, so the key must simply do nothing.
        if (!s.canKill) return;
        e.preventDefault();
        s.onOpenKill(s.current.id, s.current.company_name);
      } else if (key === 's') {
        e.preventDefault();
        setSkippedIds(function (prev) {
          return prev.concat([s.current.id]);
        });
      }
    }

    document.addEventListener('keydown', handleKeyDown);
    return function () {
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, []);

  function handleSkip() {
    if (!current) return;
    setSkippedIds(function (prev) {
      return prev.concat([current.id]);
    });
  }

  // All companies reviewed
  if (pending.length === 0) {
    return (
      <div className="sweep-focus-complete">
        <i className="bi bi-check-circle" />
        <h3>All companies reviewed!</h3>
        <p>
          You've reviewed all {companies.length} companies in this sweep.
          Switch to Table View to review or change decisions.
        </p>
      </div>
    );
  }

  if (!current) return null;

  return (
    <div className="sweep-focus">
      <div className="sweep-focus__layout">
        {/* ── Main decision card ── */}
        <div className="sweep-focus__card">
          <div className="sweep-focus__card-header">
            <span className="sweep-focus__position">
              #{currentIndex + 1} of {companies.length}
            </span>
            {currentState ? (
              <span
                className={
                  'sweep-state-badge sweep-state-badge--' + currentState.stage +
                  (currentState.is_dead ? ' sweep-state-badge--dead' : '')
                }
                title={currentState.reason || undefined}
              >
                {currentState.label}
              </span>
            ) : (
              <span className="sweep-decision-badge sweep-decision-badge--pending">
                PENDING
              </span>
            )}
          </div>

          <div className="sweep-focus__company-info">
            <h2 className="sweep-focus__name">{current.company_name}</h2>
            {current.ticker && (
              <span className="sweep-focus__ticker">{current.ticker}</span>
            )}
          </div>

          <div className="sweep-focus__details">
            <div className="sweep-focus__detail">
              <span className="sweep-focus__detail-label">Sector</span>
              <span className="sweep-focus__detail-value">
                {current.sector_label || '\u2014'}
              </span>
            </div>
            <div className="sweep-focus__detail">
              <span className="sweep-focus__detail-label">Market Cap</span>
              <span className="sweep-focus__detail-value">
                {current.market_cap || '\u2014'}
              </span>
            </div>
            {current.exchange && (
              <div className="sweep-focus__detail">
                <span className="sweep-focus__detail-label">Exchange</span>
                <span className="sweep-focus__detail-value">{current.exchange}</span>
              </div>
            )}
            <div className="sweep-focus__detail">
              <span className="sweep-focus__detail-label">ISIN</span>
              {current.isin ? (
                <span className="sweep-focus__detail-value">{current.isin}</span>
              ) : isAdmin ? (
                <input
                  key={current.id}
                  className="sweep-focus__isin-input"
                  type="text"
                  maxLength={12}
                  placeholder="add ISIN"
                  defaultValue=""
                  onBlur={(e) => onSaveIsin(current.id, e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') e.target.blur();
                  }}
                />
              ) : (
                <span className="sweep-focus__detail-value">{'—'}</span>
              )}
            </div>
          </div>

          <div className="sweep-focus__actions">
            <button
              className="sweep-focus__action-btn sweep-focus__action-btn--inbox"
              onClick={function () {
                onOpenInbox(current.id, current.company_name);
              }}
            >
              <i className="bi bi-inbox" /> Inbox
              <kbd className="sweep-focus__kbd">I</kbd>
            </button>
            {canKill && (
              <button
                className="sweep-focus__action-btn sweep-focus__action-btn--kill"
                onClick={function () {
                  onOpenKill(current.id, current.company_name);
                }}
              >
                <i className="bi bi-x-lg" /> Kill
                <kbd className="sweep-focus__kbd">K</kbd>
              </button>
            )}
            <button
              className="sweep-focus__action-btn sweep-focus__action-btn--skip"
              onClick={handleSkip}
            >
              <i className="bi bi-skip-forward" /> Skip
              <kbd className="sweep-focus__kbd">S</kbd>
            </button>
          </div>
        </div>

        {/* ── UP NEXT sidebar ── */}
        <div className="sweep-focus__sidebar">
          <h4 className="sweep-focus__sidebar-title">UP NEXT</h4>
          <div className="sweep-focus__sidebar-list">
            {/* Current company — highlighted */}
            <div className="sweep-focus__sidebar-item sweep-focus__sidebar-item--current">
              <span className="sweep-focus__sidebar-name">
                {current.company_name}
              </span>
              {current.ticker && (
                <span className="sweep-focus__sidebar-ticker">
                  {current.ticker}
                </span>
              )}
              {current.market_cap && (
                <span className="sweep-focus__sidebar-mcap">
                  {current.market_cap}
                </span>
              )}
            </div>
            {/* Upcoming companies */}
            {upNext.map(function (c) {
              return (
                <div key={c.id} className="sweep-focus__sidebar-item">
                  <span className="sweep-focus__sidebar-name">
                    {c.company_name}
                  </span>
                  {c.ticker && (
                    <span className="sweep-focus__sidebar-ticker">
                      {c.ticker}
                    </span>
                  )}
                  {c.market_cap && (
                    <span className="sweep-focus__sidebar-mcap">
                      {c.market_cap}
                    </span>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}
