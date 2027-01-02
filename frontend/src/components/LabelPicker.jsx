import { useEffect, useId, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, apiDelete, apiGet, apiPost } from "../lib/api";

const LABELS_URL = "/journal/api/labels";

// Same rule as _key() in app/services/entry_labels.py
const normalize = (text) =>
  text.normalize("NFKC").replace(/[\s_]+/g, " ").trim().toLowerCase();

// A logged-out request is redirected to the login page, which arrives as a
// successful response without our JSON.
async function request(promise) {
  const data = await promise;
  if (data?.success !== true) {
    throw new ApiError(401, "You may be logged out. Log in again in another tab, then retry.");
  }
  return data;
}

// fetch() itself rejects with a browser-specific TypeError when offline
const errorText = (e) =>
  e instanceof ApiError ? e.message : "Could not reach the server. Check your connection.";

/**
 * Pick a label from the user's own list, add a new one, or remove an unused one.
 *
 * The value is posted through a hidden input, so it works in a plain form.
 *
 * Props (passed via mountIsland from the template init script):
 *   kind          — which list: 'entry_type', 'wisdom_category', 'mistake_type'
 *   name          — name of the hidden input
 *   inputId       — id of the hidden input; the button gets `${inputId}_button`
 *   initialValue  — selected value
 *   initialLabel  — its text, shown until the list has loaded
 *   extraOptions  — [{value, label}] offered as well, but not editable
 *   placeholder   — button text when nothing is selected
 */
export function LabelPicker({
  kind,
  name,
  inputId,
  initialValue = "",
  initialLabel = "",
  extraOptions = [],
  placeholder = "Select or add",
}) {
  const [selected, setSelected] = useState({ value: initialValue, label: initialLabel });
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const [error, setError] = useState("");

  const rootRef = useRef(null);
  const buttonRef = useRef(null);
  const activeRef = useRef(null);
  const listId = useId();

  const queryClient = useQueryClient();
  const queryKey = ["entry-labels", kind];
  // networkMode "always": fail with a message when offline instead of waiting
  const { data, isFetching, isError, error: loadError, refetch } = useQuery({
    queryKey,
    queryFn: () => request(apiGet(`${LABELS_URL}/${kind}`)),
    networkMode: "always",
  });
  const labels = data?.labels || [];

  const term = normalize(search);
  const options = [...labels, ...extraOptions];
  const matches = options.filter((o) => normalize(o.label).includes(term));
  const isReserved = (data?.reserved || []).some((value) => normalize(value) === term);
  const canAdd =
    (Boolean(data) || isError) &&
    /[\p{L}\p{N}]/u.test(term) &&
    !isReserved &&
    !options.some((o) => normalize(o.label) === term || normalize(o.value) === term);
  const rowCount = matches.length + (canAdd ? 1 : 0);

  const close = (refocus = true) => {
    setOpen(false);
    setSearch("");
    setError("");
    if (refocus) buttonRef.current?.focus();
  };

  const choose = (option) => {
    setSelected({ value: option.value, label: option.label });
    close();
  };

  // The name is selected at once, so a form submitted before the request is done
  // posts what the user sees. An entry's value joins the list even if this fails.
  const add = useMutation({
    mutationFn: ({ newName }) =>
      request(apiPost(`${LABELS_URL}/${kind}`, { name: newName })),
    networkMode: "always",
    onSuccess: ({ label }, { newName }) => {
      queryClient.invalidateQueries({ queryKey });
      // Unless something else was picked meanwhile
      setSelected((now) =>
        now.value === newName ? { value: label.value, label: label.label } : now
      );
    },
    onError: (e, { newName, previous }) => {
      setSelected((now) => (now.value === newName ? previous : now));
      setError(`“${newName}” was not added. ${errorText(e)}`);
    },
  });

  const remove = useMutation({
    mutationFn: (option) => request(apiDelete(`${LABELS_URL}/${option.id}`)),
    networkMode: "always",
    onSuccess: () => {
      setError("");
      queryClient.invalidateQueries({ queryKey });
    },
    onError: (e) => setError(errorText(e)),
  });

  const addTyped = () => {
    const newName = search.trim().replace(/\s+/g, " ");
    add.mutate({ newName, previous: selected });
    choose({ value: newName, label: newName });
  };

  useEffect(() => {
    if (open) activeRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [open, activeIndex]);

  useEffect(() => {
    if (!open) return undefined;
    const onOutside = (e) => {
      if (!rootRef.current?.contains(e.target)) close(false);
    };
    document.addEventListener("mousedown", onOutside);
    return () => document.removeEventListener("mousedown", onOutside);
  }, [open]);

  const handleKeyDown = (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIndex((i) => Math.min(i + 1, rowCount - 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIndex((i) => Math.max(i - 1, 0));
    } else if (e.key === "Enter") {
      e.preventDefault(); // never submit the surrounding form
      if (activeIndex < matches.length) choose(matches[activeIndex]);
      else if (canAdd) addTyped();
    } else if (e.key === "Escape") {
      e.stopPropagation(); // close the list, not a surrounding modal
      close();
    }
  };

  return (
    <div
      className="label-picker"
      ref={rootRef}
      onBlur={(e) => {
        // Tabbing out. Not when a focused × is removed (no relatedTarget), or on a
        // click on an option in a modal (the focusable modal around us gets focus).
        const to = e.relatedTarget;
        if (open && to && !rootRef.current.contains(to) && !to.contains(rootRef.current)) close(false);
      }}
    >
      <input type="hidden" id={inputId} name={name} value={selected.value} readOnly />
      <button
        type="button"
        ref={buttonRef}
        id={`${inputId}_button`}
        className="form-select label-picker-button"
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={() => {
          if (open) return close();
          setActiveIndex(0);
          setError("");
          return setOpen(true);
        }}
      >
        {selected.label || <span className="text-muted">{placeholder}</span>}
      </button>

      {!open && error && <div className="label-picker-message text-danger" role="alert">{error}</div>}

      {open && (
        <div className="label-picker-panel">
          <input
            type="text"
            className="form-control label-picker-search"
            placeholder="Search or type a new one"
            aria-label="Search or type a new one"
            role="combobox"
            aria-expanded="true"
            aria-controls={listId}
            aria-activedescendant={rowCount ? `${listId}-${activeIndex}` : undefined}
            maxLength={50}
            autoComplete="off"
            autoFocus
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
              setActiveIndex(0);
              setError("");
            }}
            onKeyDown={handleKeyDown}
          />
          {error && <div className="label-picker-message text-danger" role="alert">{error}</div>}
          {!data && isFetching && <div className="label-picker-message">Loading…</div>}
          {isError && !isFetching && (
            <div className="label-picker-message text-danger" role="alert">
              Could not load the list. {errorText(loadError)}{" "}
              <button type="button" className="btn btn-link btn-sm p-0" onClick={() => refetch()}>
                Try again
              </button>
            </div>
          )}
          {isReserved && (
            <div className="label-picker-message">This name is used by the app. Choose another.</div>
          )}
          <ul className="label-picker-list" role="listbox" id={listId}>
            {matches.map((option, i) => (
              <li
                key={option.value}
                id={`${listId}-${i}`}
                ref={i === activeIndex ? activeRef : null}
                role="option"
                aria-selected={option.value === selected.value}
                className={`label-picker-option${i === activeIndex ? " active" : ""}`}
                onMouseEnter={() => setActiveIndex(i)}
                onClick={() => choose(option)}
              >
                <span className="label-picker-name">{option.label}</span>
                {option.value === selected.value && <i className="bi bi-check2" aria-hidden="true" />}
                {/* Not the selected one: removing it would leave the form without a value */}
                {option.id && option.count === 0 && option.value !== selected.value && (
                  <button
                    type="button"
                    className="label-picker-remove"
                    aria-label={`Remove ${option.label}`}
                    title="Remove from the list"
                    // Only the highlighted row's ×, so Tab doesn't walk the whole list
                    tabIndex={i === activeIndex ? 0 : -1}
                    disabled={remove.isPending}
                    onClick={(e) => {
                      e.stopPropagation();
                      remove.mutate(option);
                    }}
                  >
                    <i className="bi bi-x" aria-hidden="true" />
                  </button>
                )}
              </li>
            ))}
            {canAdd && (
              <li
                id={`${listId}-${matches.length}`}
                ref={activeIndex === matches.length ? activeRef : null}
                role="option"
                aria-selected="false"
                className={`label-picker-option label-picker-add${
                  activeIndex === matches.length ? " active" : ""
                }`}
                onMouseEnter={() => setActiveIndex(matches.length)}
                onClick={addTyped}
              >
                <i className="bi bi-plus-lg" aria-hidden="true" /> Add “{search.trim()}”
              </li>
            )}
          </ul>
        </div>
      )}
    </div>
  );
}
