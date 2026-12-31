// Builds the page out of elements. Strings always become text nodes, never markup.
//
// Agent text (messages, tool inputs, diffs, notes, plans, verdicts, titles) can
// hold anything, including what looks like a script. It only ever reaches the
// page through createTextNode here, so it is shown and never run. Every string
// also goes through `visible` first, so a hidden character, such as one that
// reverses the direction of text, is shown by name instead of acting on the view.

import { visible } from "./logic.js";

// Attributes whose text a person reads. They are made visible as text nodes are.
const READ_ATTRIBUTES = new Set(["aria-label", "placeholder", "title"]);

// The attributes the page may set. Nothing that loads a URL, holds a style or
// runs code is on the list, so even a mistake cannot put agent text there.
// The aria- names and tabindex only describe the page to assistive technology and the
// keyboard; like the rest, none of them loads, styles or runs anything.
const ATTRIBUTES = new Set([
  "aria-activedescendant",
  "aria-controls",
  "aria-current",
  "aria-expanded",
  "aria-keyshortcuts",
  "aria-label",
  "aria-live",
  "aria-modal",
  "aria-pressed",
  "aria-selected",
  "autocomplete",
  "checked",
  "disabled",
  "for",
  "hidden",
  "id",
  "max",
  "min",
  "name",
  "placeholder",
  "role",
  "rows",
  "spellcheck",
  "tabindex",
  "title",
  "type",
  "value",
]);

/**
 * A new element. `options` may hold `cls` (a class name or a list of them, from
 * the page's own code), `attrs` (from the list above), `on` (event listeners) and
 * `text`. Each child is a node, a string (made a text node), or null (skipped).
 */
export function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  const classes = Array.isArray(options.cls) ? options.cls : options.cls ? [options.cls] : [];
  for (const name of classes) if (name) node.classList.add(name);
  for (const [name, value] of Object.entries(options.attrs || {})) {
    if (!ATTRIBUTES.has(name)) throw new Error(`the page may not set the attribute ${name}`);
    if (value === false || value === null || value === undefined) continue;
    if (name === "value") node.value = String(value);
    else if (name === "checked") node.checked = Boolean(value);
    else if (READ_ATTRIBUTES.has(name)) node.setAttribute(name, visible(value));
    else node.setAttribute(name, value === true ? "" : String(value));
  }
  for (const [type, listener] of Object.entries(options.on || {})) {
    node.addEventListener(type, listener);
  }
  if (options.text !== undefined && options.text !== null) {
    node.appendChild(text(options.text));
  }
  append(node, ...children);
  return node;
}

/** Add children to a node: nodes as they are, anything else as text, nulls skipped. */
export function append(node, ...children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(typeof child === "object" ? child : text(child));
  }
  return node;
}

/** A text node holding a string, with its hidden characters shown. */
export function text(value) {
  return document.createTextNode(visible(value));
}

/** Remove every child of a node. */
export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
  return node;
}

/** Replace a node's children. */
export function fill(node, ...children) {
  clear(node);
  return append(node, ...children);
}
