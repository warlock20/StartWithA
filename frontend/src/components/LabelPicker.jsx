import { useEffect, useId, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiDelete, apiGet, apiPost } from "../lib/api";

const LABELS_URL = "/journal/api/labels";

// Same rule as _key() in app/services/entry_labels.py
const normalize = (text) => text.replace(/[\s_]+/g, " ").trim().toLowerCase();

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
  const listId = useId();

  const queryClient = useQueryClient();
  const queryKey = ["entry-labels", kind];
  const { data, isLoading, isError } = useQuery({
    queryKey,
    queryFn: () => apiGet(`${LABELS_URL}/${kind}`),
  });
  const labels = data?.labels || [];

  const term = normalize(search);
  const options = [...labels, ...extraOptions];
  const matches = options.filter((o) => normalize(o.label).includes(term));
  const canAdd =
    Boolean(data) && term !== "" && !options.some((o) => normalize(o.label) === term);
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

  const add = useMutation({
    mutationFn: (newName) => apiPost(`${LABELS_URL}/${kind}`, { name: newName }),
    onSuccess: ({ label }) => {
      queryClient.invalidateQueries({ queryKey });
      choose(label);
    },
    onError: (e) => setError(e.message),
  });

  const remove = useMutation({
    mutationFn: (option) => apiDelete(`${LABELS_URL}/${option.id}`),
    onSuccess: (_, option) => {
      if (option.value === selected.value) setSelected({ value: "", label: "" });
      setError("");
      queryClient.invalidateQueries({ queryKey });
    },
    onError: (e) => setError(e.message),
  });

  const addTyped = () => {
    if (!add.isPending) add.mutate(search.trim());
  };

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
    <div className="label-picker" ref={rootRef}>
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
          return setOpen(true);
        }}
      >
        {selected.label || <span className="text-muted">{placeholder}</span>}
      </button>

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
          {isLoading && <div className="label-picker-message">Loading…</div>}
          {isError && <div className="label-picker-message text-danger">Could not load the list.</div>}
          <ul className="label-picker-list" role="listbox" id={listId}>
            {matches.map((option, i) => (
              <li
                key={option.value}
                id={`${listId}-${i}`}
                role="option"
                aria-selected={option.value === selected.value}
                className={`label-picker-option${i === activeIndex ? " active" : ""}`}
                onMouseEnter={() => setActiveIndex(i)}
                onClick={() => choose(option)}
              >
                <span className="label-picker-name">{option.label}</span>
                {option.value === selected.value && <i className="bi bi-check2" aria-hidden="true" />}
                {option.id && option.count === 0 && (
                  <button
                    type="button"
                    className="label-picker-remove"
                    aria-label={`Remove ${option.label}`}
                    title="Remove from the list"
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
