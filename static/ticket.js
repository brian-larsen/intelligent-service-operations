const byId = id => document.getElementById(id);
const form = document.querySelector("form");
const fields = form.querySelector("fieldset");
const controls = [...form.querySelectorAll("input, textarea, select")];
const message = document.querySelector("[role=status]");
const results = document.querySelector("table");
const another = byId("another");
let ticketId = null;

// Storage may be blocked or full. The current page can still track a confirmed Ticket.
function useStorage(action) {
  try {
    action(sessionStorage);
  } catch {
    byId("storage-warning").hidden = false;
  }
}

useStorage(storage => { ticketId = storage.getItem("ticketId"); });

async function start() {
  const response = await fetch("/classification-options");
  const options = await response.json();
  for (const value of options.categories) byId("category_hint").add(new Option(value));
  for (const value of options.priorities) byId("priority_hint").add(new Option(value));
  if (ticketId) watch();
  else unlock();
}

function unlock() {
  message.className = "";
  fields.disabled = false;
  message.textContent = "";
}

function showValidationErrors(errors) {
  for (const control of controls) {
    const error = errors[control.id] || "";
    byId(control.id + "-error").textContent = error;
    control.setAttribute("aria-invalid", String(Boolean(error)));
  }
  const first = controls.find(control => errors[control.id]);
  if (first) first.focus();
  return Boolean(first);
}

byId("review").onclick = () => {
  byId("review").hidden = true;
  unlock();
  byId("title").focus();
};

form.onsubmit = async event => {
  event.preventDefault();
  if (fields.disabled) return;
  const errors = {};
  if (!byId("title").value.trim()) errors.title = "Enter a title.";
  if (!byId("description").value.trim()) errors.description = "Enter a description.";
  if (showValidationErrors(errors)) return;
  const body = Object.fromEntries(controls.map(control => [control.id, control.value || null]));
  fields.disabled = true;
  message.textContent = "Saving Ticket…";
  let ticket;
  try {
    const response = await fetch("/tickets", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(30000)
    });
    ticket = await response.json();
    if (response.status === 422) {
      unlock();
      for (const {loc, msg} of ticket.error.details) errors[loc.at(-1)] = msg;
      if (!showValidationErrors(errors)) message.textContent = "Please check the Ticket details.";
      return;
    }
    if (response.status !== 201 || !Number.isInteger(ticket.id)) throw new Error();
    ticketId = String(ticket.id);
  } catch {
    message.textContent = "Could not confirm creation. Submitting again may create a duplicate Ticket.";
    byId("review").hidden = false;
    return;
  }
  useStorage(storage => storage.setItem("ticketId", ticketId));
  watch(ticket);
};

const resume = byId("resume");
const retry = byId("retry");
let waiting;

function stop() {
  clearTimeout(waiting.timer);
  clearTimeout(waiting.deadline);
  waiting.controller.abort();
}

function pause(text, action) {
  stop();
  message.textContent = "Ticket #" + ticketId + " · " + text;
  message.className = "warning";
  action.hidden = another.hidden = false;
}

function watch(ticket, manual = false) {
  resume.hidden = retry.hidden = another.hidden = true;
  message.className = "";
  message.textContent = "Ticket #" + ticketId + (manual ? " · Retrying Classification…" : " · Pending");
  waiting = {controller: new AbortController()};
  waiting.deadline = setTimeout(() => {
    pause("Checking timed out. Your Ticket was saved and may still be pending.", resume);
  }, 30000);
  if (ticket) display(ticket);
  else check(manual);
}

async function check(manual = false) {
  const {signal} = waiting.controller;
  const url = "/tickets/" + ticketId;
  try {
    const response = await fetch(manual ? url + "/classify" : url, {
      method: manual ? "POST" : "GET", signal
    });
    const ticket = await response.json();
    if (signal.aborted) return;
    if (ticket.error?.code === "CLASSIFICATION_FAILED") {
      pause("Classification failed.", retry);
      return;
    }
    if (!response.ok) throw new Error();
    display(ticket);
  } catch {
    if (!signal.aborted) pause("Could not check the saved Ticket.", resume);
  }
}

resume.onclick = () => watch();
retry.onclick = () => watch(null, true);

function display(ticket) {
  for (const control of controls) control.value = ticket[control.id] ?? "";
  message.textContent = "Ticket #" + ticketId + " · " + ticket.status;
  if (ticket.status === "pending") {
    waiting.timer = setTimeout(check, 1000);
    return;
  }
  if (ticket.status === "classification_failed") {
    pause("Classification failed.", retry);
    return;
  }
  stop();
  const values = [ticket.category_hint, ticket.category, ticket.priority_hint, ticket.priority];
  results.querySelectorAll("td").forEach((cell, i) => cell.textContent = values[i] ?? "None");
  results.hidden = another.hidden = false;
}

another.onclick = () => {
  useStorage(storage => storage.removeItem("ticketId"));
  ticketId = null;
  resume.hidden = retry.hidden = results.hidden = another.hidden = true;
  form.reset();
  unlock();
  byId("title").focus();
};

start().catch(() => message.textContent = "Could not load options. Refresh to try again.");
