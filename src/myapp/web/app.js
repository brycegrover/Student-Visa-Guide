"use strict";

const $ = id => document.getElementById(id);
const form = $("question-form");
const question = $("question");
const askButton = $("ask-button");
const status = $("request-status");
const error = $("error");
const readiness = $("readiness");
const loading = $("loading");
const results = $("results");
const emptyState = $("empty-state");
const answerBox = $("answer");
const sourcesPanel = $("sources");
const dateInput = $("as-of");
const answerStale = $("answer-stale");
const answerCheck = $("answer-check");
const feedback = $("feedback");
const feedbackLabel = $("feedback-label");
const backButton = $("back-to-answer");
let answerRequestId = null; // the X-Request-ID a vote refers to
let shown = null; // the last answer on the page: { payload, body }
let busy = false;

const ASK_LIMIT_MS = 210000; // past Caddy's 200 s, so the proxy's answer arrives first
const COLLAPSED_PX = 216; // a long passage shows about eight lines until opened
const COLLAPSE_OVER_PX = 300;

const STATUS_WORDS = { // a provision's status, in words
  in_force: "In force today", superseded: "Since replaced", proposed: "Proposed, not in force",
  withdrawn: "Withdrawn",
};

const PLAIN_ERRORS = { // Caddy's 502 and 504 have no JSON body; FastAPI's 422 detail is a list
  422: "The question could not be read. Check the question and the date, then try again.",
  502: "The service is restarting. Try again in a moment.",
  504: "The answer took too long. Try again in a minute.",
};

const still = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
const stacked = () => matchMedia("(max-width: 899px)").matches; // answer above the evidence

function describeFailure(failure) {
  if (failure.name === "TimeoutError") return "The answer took too long. Please try again.";
  if (failure.name === "AbortError" || failure.name === "TypeError") {
    // Network failures: Chrome says "Failed to fetch", Safari "Load failed" or "Fetch is aborted".
    return "Could not reach the service. Check your connection, then try again.";
  }
  return failure.message || "Something went wrong. Please try again.";
}

async function readResponse(response) {
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    let message = typeof body.detail === "string" ? body.detail
      : PLAIN_ERRORS[response.status] ?? `Request failed (HTTP ${response.status}).`;
    const reason = Array.isArray(body.detail) ? body.detail[0]?.msg : undefined;
    if (response.status === 422 && typeof reason === "string" && reason.startsWith("Value error, ")) {
      message = reason.replace("Value error, ", "").replace(/^./, c => c.toUpperCase()) + ".";
    }
    const wait = Number(response.headers.get("Retry-After"));
    if (response.status === 429 && wait > 0) message = `${message.replace(/\.?$/, ".")} Try again in ${wait} seconds.`;
    throw new Error(message);
  }
  return body;
}

function formatDate(iso, options) {
  return new Date(`${iso.slice(0, 10)}T12:00:00`).toLocaleDateString("en-US", options);
}
const longDate = iso => formatDate(iso, { year: "numeric", month: "long", day: "numeric" });
const shortDate = iso => formatDate(iso, { year: "numeric", month: "short", day: "numeric" });

async function checkReadiness() {
  readiness.disabled = true;
  const text = $("readiness-text");
  try {
    const body = await readResponse(await fetch("/ready", { signal: AbortSignal.timeout(20000) }));
    showFreshness(body);
    text.textContent = body.data_as_of ? `Rules current to ${shortDate(body.data_as_of)}` : "Ready";
    readiness.dataset.ready = "true";
    readiness.title = "The search index and the model answered. Select to check again.";
  } catch (failure) {
    text.textContent = "Not ready, check again";
    readiness.dataset.ready = "false";
    readiness.title = describeFailure(failure);
  } finally {
    readiness.disabled = false;
  }
}

function showFreshness(body) {
  // How current the regulations are (#48.4): newest amendment indexed, last check of eCFR.
  if (!body.data_as_of) return;
  let text = `; the latest amendment included is from ${longDate(body.data_as_of)}`;
  if (body.checked_on) text += ` (eCFR last checked ${longDate(body.checked_on)})`;
  $("freshness").textContent = text;
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function replay(node, className) { // restart a CSS animation that the class carries
  node.classList.remove(className);
  void node.offsetWidth;
  node.classList.add(className);
}

function show(view) { // "empty", "loading" or "results": they share one place on the page
  emptyState.hidden = view !== "empty";
  loading.hidden = view !== "loading";
  results.hidden = view !== "results";
}

function reveal(node) { // scroll only when the node is mostly out of view
  const top = node.getBoundingClientRect().top;
  if (top < 0 || top > innerHeight * 0.6) node.scrollIntoView({ behavior: still() ? "auto" : "smooth", block: "start" });
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch { // no clipboard permission, or inside a frame that withholds it
    const box = element("textarea", "visually-hidden");
    box.value = text;
    document.body.append(box);
    box.select();
    const done = document.execCommand("copy");
    box.remove();
    return done;
  }
}

async function copyFrom(button, text, doneLabel = "Copied") {
  const label = button.textContent;
  button.style.minWidth = `${button.offsetWidth}px`; // the shorter label must not shrink the button
  button.textContent = (await copyText(text)) ? doneLabel : "Could not copy";
  setTimeout(() => { button.textContent = label; }, 1800);
}

function cardTitle(source) {
  // The deepest heading with words, e.g. "On-campus employment"; markers alone like "(A)" are skipped.
  const named = source.heading_path.split(" > ").map(part => part.replace(/^(\([^)]*\)\s*)+/, "").trim()).filter(Boolean);
  if (!named.length) return source.provision_id;
  const last = named.at(-1);
  // "General" alone says little: "Off-campus work authorization: General" says which.
  return /^(in )?general\.?$/i.test(last) && named.length > 1 ? `${named.at(-2)}: ${last}` : last;
}

function sentenceParts(text, check) {
  // The answer cut where the server's check cut it, so each sentence knows its sources.
  const parts = [];
  let at = 0;
  for (const item of check?.checks ?? []) {
    const found = text.indexOf(item.text, at);
    if (found === -1) return [{ text }]; // shown whole; its citations still link
    if (found > at) parts.push({ text: text.slice(at, found) });
    parts.push({ text: item.text, check: item });
    at = found + item.text.length;
  }
  if (at < text.length) parts.push({ text: text.slice(at) });
  return parts.length ? parts : [{ text }];
}

function appendWithCitations(target, text, sourceCount) {
  let start = 0;
  for (const match of text.matchAll(/\[(\d+)\]([.,;:!?)]*)/g)) {
    target.append(text.slice(start, match.index));
    const number = Number(match[1]);
    if (number >= 1 && number <= sourceCount) {
      const link = element("a", "citation", String(number));
      link.href = `#source-${number}`;
      link.dataset.n = number;
      link.setAttribute("aria-label", `Source ${number}: read the passage`);
      const glued = element("span", "nowrap"); // a full stop never starts the next line alone
      glued.append(link, match[2]);
      target.append(glued);
    } else target.append(match[0]);
    start = match.index + match[0].length;
  }
  target.append(text.slice(start));
}

const REASONS = { no_source: "no source number", unknown_source: "cites a source that isn't listed" };

function renderAnswer(text, sourceCount, check) {
  answerBox.replaceChildren();
  for (const part of sentenceParts(text, check)) {
    if (!part.check) { appendWithCitations(answerBox, part.text, sourceCount); continue; }
    const span = element("span", "sentence");
    span.dataset.sources = part.check.sources.join(" ");
    span.dataset.text = part.text;
    if (part.check.problem) {
      span.classList.add("flagged");
      span.title = `Check this against the passage: ${part.check.detail || REASONS[part.check.problem]}`;
    }
    appendWithCitations(span, part.text, sourceCount);
    answerBox.append(span);
  }
}

function fillPassage(paragraph, figures = []) {
  // A passage paragraph from its stored text, with the given figures marked.
  const raw = paragraph.dataset.raw;
  paragraph.replaceChildren();
  if (paragraph.dataset.label) paragraph.append(element("span", "child-label", `${paragraph.dataset.label} `));
  if (!figures.length) { paragraph.append(raw); return; }
  const any = figures.map(f => f.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|");
  const pattern = new RegExp(`(?<![\\w.,-])(?:${any})(?![\\w]|[.,]\\d)`, "g"); // "20", not the 20 in "120", "20.5" or "I-20"
  let at = 0;
  for (const match of raw.matchAll(pattern)) {
    paragraph.append(raw.slice(at, match.index), element("mark", "", match[0]));
    at = match.index + match[0].length;
  }
  paragraph.append(raw.slice(at));
}

function passageParagraph(className, text, label) {
  const paragraph = element("p", className);
  paragraph.dataset.raw = text;
  if (label) paragraph.dataset.label = label;
  fillPassage(paragraph);
  return paragraph;
}

function statusBadge(source, asOf) {
  let words = STATUS_WORDS[source.status] ?? String(source.status).replaceAll("_", " ");
  if (source.status === "superseded" && asOf) words = `In force on ${shortDate(asOf)}, since replaced`;
  return element("span", `badge ${source.status}`, words);
}

function renderSources(sources, asOf) {
  sourcesPanel.replaceChildren();
  $("source-count").textContent = `${sources.length} ${sources.length === 1 ? "passage" : "passages"}`;
  if (!sources.length) sourcesPanel.append(element("p", "no-sources", "No passage in the indexed rules matched this question."));
  sources.forEach((source, index) => {
    const number = index + 1;
    const card = element("article", "source-card");
    card.id = `source-${number}`;
    card.dataset.n = number;
    card.tabIndex = -1;
    card.style.setProperty("--i", index);
    const head = element("div", "source-head");
    head.append(element("span", "source-number", String(number)), element("h3", "source-title", cardTitle(source)));
    const meta = element("p", "source-meta");
    const cite = element("button", "cite-copy", source.provision_id);
    cite.type = "button";
    cite.title = "Copy this citation";
    cite.addEventListener("click", () => copyFrom(cite, source.provision_id));
    meta.append(cite, statusBadge(source, asOf));
    if (source.valid_from && source.valid_from.slice(0, 10) > "2020-01-31") { // the index starts in January 2020
      meta.append(element("span", "", `this wording since ${formatDate(source.valid_from, { year: "numeric", month: "long" })}`));
    }
    if (source.url) {
      const link = element("a", "source-link", "Read on eCFR ↗");
      Object.assign(link, { href: source.url, target: "_blank", rel: "noopener noreferrer" });
      link.setAttribute("aria-label", `Open ${source.provision_id} on eCFR in a new tab`);
      meta.append(link);
    }
    const passage = element("div", "passage");
    if (source.parent_text) passage.append(passageParagraph("parent-text", source.parent_text));
    passage.append(passageParagraph("source-text", source.text));
    for (const child of source.children ?? []) { // the subparagraphs a "...:" passage leads into
      passage.append(passageParagraph("child-text", child.text, child.label));
    }
    card.append(head, meta, passage);
    sourcesPanel.append(card);
  });
}

function collapseLongPassages() {
  // Needs the cards on screen: heights are measured, not guessed.
  for (const passage of sourcesPanel.querySelectorAll(".passage")) {
    if (passage.scrollHeight <= COLLAPSE_OVER_PX) continue;
    passage.classList.add("collapsible", "collapsed");
    passage.style.height = `${COLLAPSED_PX}px`;
    const more = element("button", "more", "Show the full passage");
    more.type = "button";
    more.setAttribute("aria-expanded", "false");
    more.addEventListener("click", () => setOpen(passage, passage.classList.contains("collapsed")));
    passage.after(more);
  }
}

function setOpen(passage, open) {
  if (!passage.classList.contains("collapsible") || open !== passage.classList.contains("collapsed")) return;
  const more = passage.nextElementSibling;
  passage.style.height = `${passage.getBoundingClientRect().height}px`; // from a number, so the height can animate
  passage.classList.toggle("collapsed", !open);
  void passage.offsetHeight;
  passage.style.height = `${open ? passage.scrollHeight : COLLAPSED_PX}px`;
  more.textContent = open ? "Show less" : "Show the full passage";
  more.setAttribute("aria-expanded", String(open));
  if (open) setTimeout(() => { if (!passage.classList.contains("collapsed")) passage.style.height = "auto"; }, 360);
}

function markFigures(card, figures) {
  for (const paragraph of sourcesPanel.querySelectorAll(".passage p")) {
    fillPassage(paragraph, paragraph.closest(".source-card") === card ? figures : []);
  }
}

function figuresIn(sentence) {
  // The numbers a sentence states, e.g. "20" and "12", to find them in its source.
  const plain = (sentence?.dataset.text ?? "").replace(/\[\d+\]/g, " ");
  const found = plain.match(/(?<![\w-])\d[\d,]*(?:\.\d+)?(?!\w)/g) ?? []; // not the 1 in "F-1" or the 983 in "I-983"
  return [...new Set(found)].sort((a, b) => b.length - a.length);
}

function openSource(link) {
  const card = $(`source-${link.dataset.n}`);
  if (!card) return;
  const passage = card.querySelector(".passage");
  setOpen(passage, true);
  markFigures(card, figuresIn(link.closest(".sentence")));
  replay(card, "arrived");
  card.scrollIntoView({ behavior: still() ? "auto" : "smooth", block: "nearest" });
  card.focus({ preventScroll: true });
  backButton.hidden = !stacked(); // on a phone the answer is now off screen
}

function setLit(n, on) {
  $(`source-${n}`)?.classList.toggle("lit", on);
}

let litSentence = null;
let litCard = null;

function lightSentence(node) {
  // Pointing at a sentence, or one of its citations, lights the passages behind it.
  if (node === litSentence) return;
  for (const n of litSentence?.dataset.sources.split(" ").filter(Boolean) ?? []) setLit(n, false);
  litSentence?.classList.remove("lit");
  litSentence = node;
  for (const n of node?.dataset.sources.split(" ").filter(Boolean) ?? []) setLit(n, true);
  node?.classList.add("lit");
}

function lightCard(card) {
  // Pointing at a passage lights the sentences and citations that rest on it.
  if (card === litCard) return;
  const toggle = (which, on) => {
    if (!which) return;
    const n = which.dataset.n;
    for (const s of answerBox.querySelectorAll(".sentence")) if (s.dataset.sources.split(" ").includes(n)) s.classList.toggle("lit", on);
    for (const c of answerBox.querySelectorAll(`.citation[data-n="${n}"]`)) c.classList.toggle("lit", on);
  };
  toggle(litCard, false);
  litCard = card;
  toggle(card, true);
}

function sentenceAt(target) {
  const sentence = target.closest?.(".sentence");
  if (sentence) return sentence;
  const lone = target.closest?.(".citation"); // an answer the check could not split
  if (!lone) return null;
  lone.dataset.sources = lone.dataset.n;
  return lone;
}

function modelName(name) {
  const gemini = /gemini-([\d.]+)-(flash-lite|flash|pro)/i.exec(name ?? "");
  if (gemini) return `Gemini ${gemini[1]} ${{ "flash-lite": "Flash-Lite", flash: "Flash", pro: "Pro" }[gemini[2].toLowerCase()]}`;
  if (/1\.5B/i.test(name ?? "")) return "Qwen2.5-1.5B on this app's server";
  return name;
}

function renderCheck(check) {
  // The code's check of each sentence against its sources (#57, cause 4).
  answerCheck.replaceChildren();
  answerCheck.hidden = !check || !check.sentences;
  if (answerCheck.hidden) return;
  const problems = check.checks.filter(c => c.problem);
  answerCheck.className = problems.length ? "answer-check" : "answer-check ok";
  if (!problems.length) {
    answerCheck.textContent = "✓ Checked: every sentence cites a listed source, and every number in it appears in that source.";
    return;
  }
  answerCheck.append(element("strong", "", `Check ${problems.length} of ${check.sentences} sentences against the passages (underlined above):`));
  const list = element("ul");
  const quote = text => (text.length > 90 ? `${text.slice(0, 87).trimEnd()}…` : text);
  for (const p of problems) list.append(element("li", "", `"${quote(p.text)}" (${p.detail || REASONS[p.problem]})`));
  answerCheck.append(list);
}

async function vote(button) {
  if (!answerRequestId) return;
  for (const b of feedback.querySelectorAll("button")) { b.disabled = true; b.setAttribute("aria-pressed", String(b === button)); }
  try {
    await readResponse(await fetch("/feedback", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ request_id: answerRequestId, vote: button.dataset.vote }),
      signal: AbortSignal.timeout(10000),
    }));
    feedbackLabel.textContent = "Thanks. Your rating helps us find wrong answers.";
  } catch (failure) {
    feedbackLabel.textContent = `Your rating was not sent: ${describeFailure(failure)}`;
    for (const b of feedback.querySelectorAll("button")) b.disabled = false;
  }
}

function resetFeedback(requestId, show) {
  answerRequestId = requestId;
  feedback.hidden = !show || !requestId;
  feedbackLabel.textContent = "Was this answer helpful?";
  for (const b of feedback.querySelectorAll("button")) { b.disabled = false; b.setAttribute("aria-pressed", "false"); }
}

function today() {
  return new Date().toLocaleDateString("en-CA"); // YYYY-MM-DD in the user's time zone
}

function getVisa() {
  return form.querySelector("input[name=visa]:checked")?.value ?? "";
}

function setVisa(value) {
  for (const radio of form.querySelectorAll("input[name=visa]")) radio.checked = radio.value === value;
}

function requestTags(payload) {
  return [payload.visa_type ?? "All student visas", payload.as_of ? `Rules as of ${shortDate(payload.as_of)}` : "Rules in force today"];
}

function renderContext(payload) {
  $("answer-heading").textContent = payload.question;
  $("answer-context").replaceChildren(...requestTags(payload).map(text => element("span", "tag", text)));
}

function answerAsText() {
  // The answer with its sources, for pasting into an email to an adviser.
  const { payload, body } = shown;
  const lines = [`Question: ${payload.question} (${requestTags(payload).join(", ")})`, "", body.answer, ""];
  body.sources.forEach((source, index) => {
    lines.push(`[${index + 1}] ${source.provision_id}, ${cardTitle(source)}${source.url ? `. ${source.url}` : ""}`);
  });
  lines.push("", `Not legal advice. From ${location.origin}`);
  return lines.join("\n");
}

function startTimer() {
  const started = Date.now();
  const elapsed = $("elapsed");
  const tick = () => { elapsed.textContent = `${Math.round((Date.now() - started) / 1000)} s`; };
  tick();
  const timer = setInterval(tick, 1000);
  return () => clearInterval(timer);
}

function fail(message) {
  error.textContent = message;
  error.hidden = false;
}

async function ask({ remember = true } = {}) {
  if (busy) return;
  const text = question.value.trim();
  if (!/\p{L}/u.test(text)) {
    fail("Type a question with at least one word.");
    question.focus();
    return;
  }
  busy = true;
  error.hidden = true;
  backButton.hidden = true;
  askButton.disabled = true;
  const payload = { question: text };
  if (getVisa()) payload.visa_type = getVisa();
  if (dateInput.value) payload.as_of = dateInput.value;
  if (remember) { // in the tab's history, not the URL, so the question never leaves the browser
    history.pushState({ q: text, visa: getVisa(), date: dateInput.value }, "", location.pathname);
  }
  show("loading");
  replay(loading, "entering");
  reveal(loading);
  status.textContent = "Finding the rules and writing a cited answer.";
  const stopTimer = startTimer();
  try {
    const response = await fetch("/ask", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload), signal: AbortSignal.timeout(ASK_LIMIT_MS),
    });
    const body = await readResponse(response);
    shown = { payload, body };
    lightSentence(null);
    lightCard(null);
    renderContext(payload);
    renderSources(body.sources, payload.as_of);
    renderAnswer(body.answer, body.sources.length, body.check);
    renderCheck(body.check);
    const writer = modelName(body.model);
    $("answer-model").textContent = writer ? `Written by ${writer}.` : "";
    resetFeedback(response.headers.get("X-Request-ID"), body.status !== "model_unavailable");
    const hasReferences = answerBox.querySelector(".citation") !== null;
    const note = body.status === "insufficient_evidence" ? "The indexed rules did not return enough evidence for this question."
      : body.status === "model_unavailable" ? "No written answer right now. The passages matched your question; try again in a minute for a written answer."
      : hasReferences ? "" : "The model did not add source numbers. The passages it was given are listed for review.";
    $("answer-note").textContent = note;
    $("answer-note").hidden = !note;
    answerStale.hidden = true;
    results.classList.remove("is-stale");
    show("results");
    collapseLongPassages();
    replay(results, "entering");
    setTimeout(() => results.classList.remove("entering"), 900); // or it would outrank a card's own highlight
    status.textContent = "The answer is ready.";
  } catch (failure) {
    show(shown ? "results" : "empty");
    fail(describeFailure(failure));
    status.textContent = "";
  } finally {
    stopTimer();
    askButton.disabled = false;
    busy = false;
  }
}

function restore(state) {
  // The back button and a reload bring the question back from the tab's history.
  question.value = state?.q ?? "";
  if (state) setVisa(state.visa);
  dateInput.value = state?.date ?? "";
  fitQuestion();
  if (question.value) ask({ remember: false });
  else { shown = null; show("empty"); }
}

function fitQuestion() { // the box grows with the question, up to its CSS max-height
  question.style.height = "auto";
  question.style.height = `${question.scrollHeight + 2}px`;
}

function markStale() {
  if (results.hidden) return;
  answerStale.hidden = false;
  results.classList.add("is-stale");
}

form.addEventListener("submit", event => {
  event.preventDefault();
  ask();
});

question.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit(); // runs the form's own checks, such as the date range
  }
});
question.addEventListener("input", fitQuestion);
form.addEventListener("input", markStale);

document.addEventListener("keydown", event => {
  // "/" jumps to the question from anywhere outside a text field
  if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.target.closest("input, textarea, select, [contenteditable]")) return;
  event.preventDefault();
  question.focus();
  question.select();
});

document.querySelectorAll("[data-question]").forEach(button => button.addEventListener("click", () => {
  question.value = button.dataset.question;
  if (button.dataset.visa) setVisa(button.dataset.visa);
  fitQuestion();
  form.requestSubmit(); // the previous question is one Back away
}));

answerBox.addEventListener("click", event => {
  const link = event.target.closest(".citation");
  if (!link) return;
  // Following the #source-n link would add a history entry with no question
  // in it, and the popstate handler would clear the answer.
  event.preventDefault();
  openSource(link);
});
answerBox.addEventListener("mouseover", event => lightSentence(sentenceAt(event.target)));
answerBox.addEventListener("mouseleave", () => lightSentence(null));
answerBox.addEventListener("focusin", event => lightSentence(sentenceAt(event.target)));
answerBox.addEventListener("focusout", () => lightSentence(null));
sourcesPanel.addEventListener("mouseover", event => lightCard(event.target.closest(".source-card")));
sourcesPanel.addEventListener("mouseleave", () => lightCard(null));

backButton.addEventListener("click", () => {
  backButton.hidden = true;
  results.scrollIntoView({ behavior: still() ? "auto" : "smooth", block: "start" });
});
$("ask-again").addEventListener("click", () => form.requestSubmit());
$("copy-answer").addEventListener("click", event => { if (shown) copyFrom(event.currentTarget, answerAsText()); });
$("print-answer").addEventListener("click", () => window.print());
readiness.addEventListener("click", checkReadiness);
feedback.querySelectorAll("button").forEach(button => button.addEventListener("click", () => vote(button)));

if (window.self !== window.top) { // inside the portfolio page: show only the tool
  document.documentElement.classList.add("embedded");
  $("open-full").hidden = false;
}
dateInput.max = today();
window.addEventListener("popstate", event => {
  if (event.state === null && location.hash) return; // a jump within the page, not a question
  restore(event.state);
});
checkReadiness();
restore(history.state);
