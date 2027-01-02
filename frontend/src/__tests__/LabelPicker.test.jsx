import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LabelPicker } from "../components/LabelPicker";

let labels;
const calls = [];

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

beforeEach(() => {
  calls.length = 0;
  labels = [
    { id: 1, value: "valuation", label: "Valuation", count: 2 },
    { id: 2, value: "macro", label: "Macro", count: 0 },
  ];
  vi.stubGlobal("fetch", vi.fn(async (url, { method, body }) => {
    calls.push([method, url]);
    if (method === "POST") {
      const label = { id: 3, value: "Banking", label: JSON.parse(body).name, count: 0 };
      labels = [...labels, label];
      return json({ success: true, label });
    }
    if (method === "DELETE") labels = labels.filter((l) => !url.endsWith(`/${l.id}`));
    return json({ success: true, labels, reserved: ["mistake"] });
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function open(props = {}) {
  const onSubmit = vi.fn((e) => e.preventDefault());
  const { container } = render(
    <QueryClientProvider client={new QueryClient()}>
      <form onSubmit={onSubmit}>
        <LabelPicker kind="wisdom_category" name="note_category" inputId="cat" {...props} />
      </form>
    </QueryClientProvider>
  );
  fireEvent.click(container.querySelector("#cat_button"));
  await screen.findByText("Valuation");
  return { value: () => container.querySelector("#cat").value, search: screen.getByRole("combobox"), onSubmit };
}

describe("LabelPicker", () => {
  it("posts the chosen value through the hidden input", async () => {
    const { value } = await open();
    fireEvent.click(screen.getByText("Valuation"));
    expect(value()).toBe("valuation");
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("adds a typed name with Enter and selects it, without submitting the form", async () => {
    const { value, search, onSubmit } = await open();
    fireEvent.change(search, { target: { value: "Banking" } });
    fireEvent.keyDown(search, { key: "Enter" });
    await waitFor(() => expect(value()).toBe("Banking"));
    expect(calls).toContainEqual(["POST", "/journal/api/labels/wisdom_category"]);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("holds the new name before the server has answered", async () => {
    const { value, search } = await open({ initialValue: "macro", initialLabel: "Macro" });
    fetch.mockImplementationOnce(() => new Promise(() => {}));
    fireEvent.change(search, { target: { value: " Banking  basics " } });
    fireEvent.keyDown(search, { key: "Enter" });
    expect(value()).toBe("Banking basics");
  });

  it.each([
    ["offline", () => Promise.reject(new TypeError("Failed to fetch")), /Check your connection/],
    ["logged out", () => Promise.resolve(new Response("<html>", { status: 200 })), /logged out/],
  ])("goes back to the old value and says why when %s", async (_, answer, message) => {
    const { value, search } = await open({ initialValue: "macro", initialLabel: "Macro" });
    fetch.mockImplementationOnce(answer);
    fireEvent.change(search, { target: { value: "Banking" } });
    fireEvent.keyDown(search, { key: "Enter" });
    expect((await screen.findByRole("alert")).textContent).toMatch(message);
    expect(value()).toBe("macro");
  });

  it("does not offer reserved names or names without letters or numbers", async () => {
    const { search } = await open();
    for (const name of ["Mistake", "__", "!!"]) {
      fireEvent.change(search, { target: { value: name } });
      expect(screen.queryByText(/^Add/)).toBeNull();
    }
  });

  it("does not offer to add a name that exists", async () => {
    const { search } = await open();
    fireEvent.change(search, { target: { value: "  MACRO " } });
    expect(screen.queryByText(/^Add/)).toBeNull();
  });

  it("closes when focus moves on, but not when it moves to a modal around it", async () => {
    const { search } = await open();
    fireEvent.blur(search, { relatedTarget: search.closest("form") });
    expect(screen.queryByRole("combobox")).not.toBeNull();
    const next = document.body.appendChild(document.createElement("input"));
    fireEvent.blur(search, { relatedTarget: next });
    expect(screen.queryByRole("combobox")).toBeNull();
    next.remove();
  });

  it("removes only unused labels", async () => {
    await open();
    expect(screen.queryByLabelText("Remove Valuation")).toBeNull();
    fireEvent.click(screen.getByLabelText("Remove Macro"));
    await waitFor(() => expect(screen.queryByLabelText("Remove Macro")).toBeNull());
    expect(calls).toContainEqual(["DELETE", "/journal/api/labels/2"]);
  });

  it("does not remove the selected label, which would leave no value", async () => {
    await open({ initialValue: "macro", initialLabel: "Macro" });
    expect(screen.queryByLabelText("Remove Macro")).toBeNull();
  });
});
