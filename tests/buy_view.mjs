// Runs the value form's functions and the payment failure messages from app/buy.js in Node, with a
// bare-bones stand-in for the DOM.
// tests/test_buy_value.py starts it: `node tests/buy_view.mjs app/buy.js`, with JSON on stdin
//   { "forms": [{ "<field name>": "<what was typed>", ... }],
//     "results": [<a /v1/value answer>, ...], "costs": [<the `cost` valueBody gave for it, or null>, ...],
//     "windows": [<an offer, e.g. { "maxTimeoutSeconds": 300 }>, ...],
//     "failures": [<failureMessage's argument: { status, statusText, settlement, required, body, sent }>, ...],
//     "switchErrors": [<an error a wallet threw for wallet_switchEthereumChain>, ...] }
// and reads JSON from stdout
//   { "bodies": [{ "body": {...}, "cost": {...} } | { "problem": [field, message] }],
//     "lines": ["<the line under the cost boxes for each form>"],
//     "views": ["<the result view as HTML>", ...],
//     "windows": [null when signingWindowProblem accepts the offer, else its refusal message],
//     "failures": ["<the status line for each failure, as HTML>", ...],
//     "unknownChain": [<whether the page offers to add the chain after each switch error>, ...],
//     "defaults": { "rate", "hours", "line", "notes", "benchmark" } }
// Nothing here talks to a network, a wallet or the page.

import { readFileSync } from "node:fs";
import vm from "node:vm";

class Text {
  constructor(text) {
    this.text = text;
  }
}

class Element {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.children = [];
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }
  set className(value) {
    this.attrs.class = value;
  }
  append(...nodes) {
    for (const node of nodes) this.children.push(typeof node === "string" ? new Text(node) : node);
  }
}

const escape = (text) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const html = (node) =>
  node instanceof Text
    ? escape(node.text)
    : `<${node.tag}${Object.entries(node.attrs).map(([k, v]) => ` ${k}="${escape(v)}"`).join("")}>${node.children.map(html).join("")}</${node.tag}>`;

const context = vm.createContext({
  window: { addEventListener() {}, dispatchEvent() {} },
  document: { readyState: "loading", addEventListener() {}, createElement: (tag) => new Element(tag) },
  Node: Element,
  module: { exports: {} },
});
vm.runInContext(readFileSync(process.argv[2], "utf8"), context, { filename: process.argv[2] });
const { valueBody, renderValue, applyBenchmark, benchmarkNotes, monthlyLine, BENCHMARK, failureMessage, signingWindowProblem, unknownChain } =
  context.module.exports;

// A form whose every field reads as empty unless the test typed something into it.
const formOf = (fields) => ({ elements: new Proxy(fields, { get: (typed, name) => ({ value: name in typed ? typed[name] : "" }) }) });

const input = JSON.parse(readFileSync(0, "utf8"));
const blank = { elements: { developer_cost_usd_per_hour: { value: "" }, hours_per_month: { value: "" } } };
applyBenchmark(blank);
const output = {
  bodies: (input.forms || []).map((fields) => JSON.parse(JSON.stringify(valueBody(formOf(fields))))),
  lines: (input.forms || []).map((fields) => monthlyLine(formOf(fields))),
  views: (input.results || []).map((result, i) => Array.from(renderValue(result, (input.costs || [])[i])).map(html).join("")),
  failures: (input.failures || []).map((failure) => [failureMessage(failure)].flat().map((part) => (typeof part === "string" ? escape(part) : html(part))).join("")),
  windows: (input.windows || []).map((offer) => signingWindowProblem(offer)),
  unknownChain: (input.switchErrors || []).map((error) => unknownChain(error)),
  defaults: {
    rate: blank.elements.developer_cost_usd_per_hour.value,
    hours: blank.elements.hours_per_month.value,
    line: monthlyLine(blank),
    notes: benchmarkNotes(),
    benchmark: BENCHMARK,
  },
};
process.stdout.write(JSON.stringify(output));
