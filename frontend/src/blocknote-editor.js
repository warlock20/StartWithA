import React from "react";
import { createRoot } from "react-dom/client";
import { BlockNoteEditor } from "./components/BlockNoteEditor";
import { BlockNoteWithTOC } from "./components/BlockNoteWithTOC";

/**
 * Initialize BlockNote Editor
 * Called from Flask template to mount React component
 *
 * @param {string} elementId - DOM element ID to mount to
 * @param {object} config - Editor configuration
 */
window.initBlockNoteEditor = function (elementId, config = {}) {
  const container = document.getElementById(elementId);

  if (!container) {
    console.error(`Element #${elementId} not found`);
    return null;
  }

  const root = createRoot(container);

  // Fetch initial content from API
  const loadInitialContent = async () => {
    if (config.getResearchNotesUrl) {
      try {
        const response = await fetch(config.getResearchNotesUrl);
        const data = await response.json();

        // Support different content fields (e.g., 'content', 'takeaways')
        const contentField = config.contentField || 'content';
        return data.success ? (data[contentField] || "") : "";
      } catch (error) {
        console.error("Failed to load initial content:", error);
        return "";
      }
    }
    return config.initialContent || "";
  };

  // Save handler
  const handleSave = async (json, blocks) => {
    // Option 1: Direct onChange callback (for custom save handling)
    if (config.onChange) {
      try {
        await config.onChange(json, blocks);
      } catch (error) {
        console.error("onChange error:", error);
        throw error;
      }
      return;
    }

    // Option 2: URL-based save
    if (config.saveResearchNotesUrl) {
      try {
        // Support different content fields (e.g., 'content', 'takeaways')
        const contentField = config.contentField || 'content';
        const payload = {};
        payload[contentField] = json;

        const response = await fetch(config.saveResearchNotesUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });

        const data = await response.json();

        if (!data.success) {
          throw new Error(data.error || "Save failed");
        }

        // Call custom onSave callback if provided
        if (config.onSave) {
          config.onSave(data);
        }
      } catch (error) {
        console.error("Save error:", error);
        throw error;
      }
    }
  };

  // Selection change handler for snippets
  const handleSelectionChange = (selection) => {
    const selectedText = selection ? selection.toString() : "";

    if (config.onSelectionChange) {
      config.onSelectionChange(selectedText, selection);
    }

    // Update global variable for snippet functionality
    if (window.selectedSnippetText !== undefined) {
      window.selectedSnippetText = selectedText;
    }

    // Show/hide snippet button
    const snippetBtn = document.getElementById("saveSnippetBtn");
    if (snippetBtn) {
      if (selectedText && selectedText.length > 0) {
        snippetBtn.style.display = "block";
      } else {
        snippetBtn.style.display = "none";
      }
    }
  };

  // Load content and render
  loadInitialContent().then((initialContent) => {
    root.render(
      <BlockNoteEditor
        initialContent={initialContent}
        onSave={handleSave}
        onSelectionChange={handleSelectionChange}
        placeholder={config.placeholder}
        editorId={elementId}
        // Without a save target (a form that posts the content) nothing is saved
        showSaveStatus={config.showSaveStatus ?? Boolean(config.onChange || config.saveResearchNotesUrl)}
        savedLabel={config.savedLabel}
      />
    );
  });

  return root;
};

/**
 * Initialize BlockNote Editor with Table of Contents Sidebar
 * Enhanced version with navigation for long documents
 *
 * @param {string} elementId - DOM element ID to mount to
 * @param {object} config - Editor configuration (same as initBlockNoteEditor, plus showTOC)
 */
window.initBlockNoteEditorWithTOC = function (elementId, config = {}) {
  const container = document.getElementById(elementId);

  if (!container) {
    console.error(`Element #${elementId} not found`);
    return null;
  }

  const root = createRoot(container);

  // Fetch initial content from API
  const loadInitialContent = async () => {
    if (config.getResearchNotesUrl) {
      try {
        const response = await fetch(config.getResearchNotesUrl);
        const data = await response.json();

        // Support different content fields (e.g., 'content', 'takeaways')
        const contentField = config.contentField || 'content';
        return data.success ? (data[contentField] || "") : "";
      } catch (error) {
        console.error("Failed to load initial content:", error);
        return "";
      }
    }
    return config.initialContent || "";
  };

  // Save handler
  const handleSave = async (json, blocks) => {
    // Option 1: Direct onChange callback (for custom save handling)
    if (config.onChange) {
      try {
        await config.onChange(json, blocks);
      } catch (error) {
        console.error("onChange error:", error);
        throw error;
      }
      return;
    }

    // Option 2: URL-based save
    if (config.saveResearchNotesUrl) {
      try {
        // Support different content fields (e.g., 'content', 'takeaways')
        const contentField = config.contentField || 'content';
        const payload = {};
        payload[contentField] = json;

        const response = await fetch(config.saveResearchNotesUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });

        const data = await response.json();

        if (!data.success) {
          throw new Error(data.error || "Save failed");
        }

        if (config.onSave) {
          config.onSave(data);
        }
      } catch (error) {
        console.error("Save error:", error);
        throw error;
      }
    }
  };

  // Selection change handler
  const handleSelectionChange = (selection) => {
    const selectedText = selection ? selection.toString() : "";

    if (config.onSelectionChange) {
      config.onSelectionChange(selectedText, selection);
    }

    if (window.selectedSnippetText !== undefined) {
      window.selectedSnippetText = selectedText;
    }

    const snippetBtn = document.getElementById("saveSnippetBtn");
    if (snippetBtn) {
      if (selectedText && selectedText.length > 0) {
        snippetBtn.style.display = "block";
      } else {
        snippetBtn.style.display = "none";
      }
    }
  };

  // Load content and render with TOC
  loadInitialContent().then((initialContent) => {
    root.render(
      <BlockNoteWithTOC
        initialContent={initialContent}
        onSave={handleSave}
        onSelectionChange={handleSelectionChange}
        placeholder={config.placeholder}
        editorId={elementId}
        showTOC={config.showTOC !== false} // Default true
      />
    );
  });

  return root;
};

/**
 * Get editor content as JSON
 * Useful for exporting or manual saves
 */
window.getBlockNoteContent = function (elementId) {
  const container = document.getElementById(elementId);
  if (container && container._reactRootContainer) {
    // Access editor instance and get content
    // This would need to be implemented via ref
    console.warn("getBlockNoteContent not yet implemented");
    return null;
  }
  return null;
};

// Export for potential direct imports
export { BlockNoteEditor, BlockNoteWithTOC };
