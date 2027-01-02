import { mountIsland } from "./lib/mountIsland";
import { LabelPicker } from "./components/LabelPicker";

/**
 * Mount a LabelPicker: choose an entry type or category, or add your own.
 *
 * Usage (in Jinja2 template; kinds are listed in app/services/entry_labels.py):
 *   window.initLabelPicker('wisdom-category-mount', {
 *     kind: 'wisdom_category',
 *     name: 'note_category',
 *     inputId: 'note_category',
 *     initialValue: 'valuation',
 *     initialLabel: 'Valuation'
 *   });
 */
window.initLabelPicker = function (elementId, config) {
  return mountIsland(elementId, LabelPicker, config);
};
