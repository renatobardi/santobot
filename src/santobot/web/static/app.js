// Live updates. All HTML comes rendered and escaped from the server; text that arrives in
// events is only ever inserted as text.
"use strict";

const notice = () => document.getElementById("aviso");

function warn(message) {
  const line = document.createElement("p");
  line.className = "notice error";
  line.textContent = message;
  notice().replaceChildren(line);
}

// --- the token that shows a request is ours ------------------------------------------------

// The cookie also goes to every other port of this machine, so it is not enough to read or
// change anything. The token comes once, after the # of the launch link, which no server sees,
// and is kept where only this very address (port included) can read it.
const KEPT = "santobot.csrf";
const given = /^#csrf=([\w-]+)$/.exec(location.hash)?.[1];
if (given) history.replaceState(null, "", location.href.split("#")[0]);
let token = "";

const request = (url, options = {}) =>
  fetch(url, { ...options, cache: "no-store", headers: { "X-CSRF-Token": token } });

const isRefusal = (status) => status === 401 || status === 403;

const askForTheLink = () => warn(
  "Abra o link impresso pelo santobot serve. " +
    "Se ele já foi usado, encerre o SantoBot no terminal e inicie de novo.",
);

document.addEventListener("htmx:configRequest", (event) => {
  event.detail.headers["X-CSRF-Token"] = token;
});

async function fetchPage(url) {
  const response = await request(url);
  if (!response.ok) throw new Error(`${response.status} ${url}`);
  return response.status === 204 ? "" : response.text();
}

const parse = (html) => new DOMParser().parseFromString(html, "text/html");

// --- parts of the page that follow the server ----------------------------------------------

const isTyping = (element) => {
  const active = document.activeElement;
  return element.contains(active) && active.matches("input:not([type=checkbox]), select, textarea");
};

const waiting = new Set(); // ids to refresh once the person leaves the field they are in

// Take the current version of an element from `data-from`, keeping what the person did to it.
async function refresh(id) {
  const old = document.getElementById(id);
  if (!old) return;
  const page = parse(await fetchPage(old.dataset.from));
  const fresh = page.getElementById(id);
  const current = document.getElementById(id);
  if (!fresh || !current) return;
  if (isTyping(current)) {
    waiting.add(id);
    return;
  }
  for (const details of current.querySelectorAll("details[open][id]")) {
    const same = page.getElementById(details.id);
    if (same) same.open = true;
  }
  if (fresh.isEqualNode(current)) return;
  const ticked = [...current.querySelectorAll("input[type=checkbox][id]:checked")].map((box) => box.id);
  const focused = current.contains(document.activeElement) ? document.activeElement.id : "";
  const node = document.adoptNode(fresh);
  current.replaceWith(node);
  htmx.process(node);
  for (const boxId of ticked) {
    const box = document.getElementById(boxId);
    // "Select all" never stretches to requests that arrived afterwards.
    if (box && !box.dataset.selectAll) box.checked = true;
  }
  if (focused) document.getElementById(focused)?.focus({ preventScroll: true });
  if (id === "pendentes") showPendingInTitle();
}

const timers = new Map();

function refreshSoon(id) {
  clearTimeout(timers.get(id));
  timers.set(id, setTimeout(() => refresh(id).catch(console.warn), 100));
}

document.addEventListener("focusout", () => {
  setTimeout(() => {
    const ids = [...waiting];
    waiting.clear();
    ids.forEach(refreshSoon);
  });
});

let title = document.title;
let counted = null; // what was last shown, so that only a change is announced
let screenNote = ""; // before the title: the countdown to a capture, or that it is ready

function showTitle(count) {
  document.title = screenNote + (count ? `(${count}) ${title}` : title);
}

const pendingCount = () => Number(document.getElementById("pendentes")?.dataset.count ?? 0);

function noteInTitle(note) {
  screenNote = note;
  showTitle(pendingCount());
}

function showPendingInTitle() {
  const count = pendingCount();
  showTitle(count);
  const announced = document.getElementById("anuncio");
  if (announced && counted !== null && count !== counted) {
    announced.textContent = count ? `Aprovações pendentes: ${count}` : "Nenhuma aprovação pendente";
  }
  counted = count;
}

// --- notices -----------------------------------------------------------------------------------

// The server words them, and sends none of a kind that is off.
const tabs = new BroadcastChannel("santobot.notices");
const lookedAt = new Set(); // ids of events the person is looking at in some tab
tabs.onmessage = ({ data }) => lookedAt.add(data);

function tell({ id, notice }) {
  const looking = document.visibilityState === "visible" && document.hasFocus();
  if (looking && notice.seen_on.includes(location.pathname)) {
    tabs.postMessage(id);
    return;
  }
  if (window.Notification?.permission !== "granted") return;
  setTimeout(() => { // time for the tab the person is looking at to say so
    if (lookedAt.has(id)) return;
    // Every tab shows it: with the same tag, each takes the place of the other.
    const shown = new Notification(notice.text, { tag: `santobot-${id}` });
    shown.onclick = () => {
      window.focus();
      if (location.pathname !== notice.url) location.assign(notice.url);
      shown.close();
    };
  }, 300);
}

const PERMISSION = {
  default: "Avisos ainda não ativados neste navegador.",
  granted: "Avisos ativados neste navegador.",
  denied: "Avisos bloqueados neste navegador.",
  unsupported: "Este navegador não oferece avisos.",
};

const HOW_TO_ALLOW =
  "Para permitir: abra as configurações do site (ícone ao lado do endereço), libere as " +
  "notificações e recarregue a página. O número no título da aba continua funcionando.";

function showPermission() {
  const state = document.getElementById("estado-avisos");
  if (!state) return;
  const permission = window.Notification?.permission ?? "unsupported";
  state.textContent = PERMISSION[permission];
  document.getElementById("ativar-avisos").hidden = ["granted", "unsupported"].includes(permission);
}

// Permission is only ever asked from here: by a click of the person.
document.addEventListener("click", async (event) => {
  if (!event.target.closest("#ativar-avisos")) return;
  if (Notification.permission === "default") await Notification.requestPermission();
  showPermission();
  if (Notification.permission === "denied") {
    document.getElementById("estado-avisos").textContent = HOW_TO_ALLOW;
  }
});

const followers = () => [...document.querySelectorAll("[data-refresh]")];

// Server-Sent Events by hand: EventSource cannot send the token. Returns how to stop.
function listen(url, { onOpen, onEvent }) {
  const stop = new AbortController();
  const run = async () => {
    while (!stop.signal.aborted) {
      try {
        const response = await request(url, { signal: stop.signal });
        if (!response.ok) return; // like EventSource, which only insists on lost connections
        onOpen();
        await readEvents(response.body, onEvent);
      } catch (error) {
        if (!stop.signal.aborted) console.warn(error);
      }
      await new Promise((resolve) => setTimeout(resolve, 3000));
    }
  };
  run();
  return () => stop.abort();
}

async function readEvents(body, onEvent) {
  const reader = body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    const frames = (pending + value).split("\n\n");
    pending = frames.pop();
    for (const frame of frames) {
      const data = frame.split("\n").find((line) => line.startsWith("data: "));
      if (data) onEvent(JSON.parse(data.slice("data: ".length)));
    }
  }
}

function followServer() {
  listen("/events", {
    // Also after a reconnection: whatever happened in between is in the pages, not in the stream.
    onOpen: () => followers().forEach((element) => refreshSoon(element.id)),
    onEvent: (event) => {
      if (event.notice) tell(event);
      for (const element of followers()) {
        const follows = element.dataset.refresh.split(" ").includes(event.kind);
        const agent = element.dataset.agent;
        if (follows && (!agent || agent === event.agent_id)) refreshSoon(element.id);
      }
    },
  });
}

// --- conversation ----------------------------------------------------------------------------

function followConversation(log) {
  const scroller = document.getElementById("rolagem");
  const typing = document.getElementById("digitando");
  const typed = typing.querySelector(".text");
  let stop = null;
  let work = Promise.resolve(); // one step at a time, so that events stay in order

  const later = (step) => {
    work = work.then(step).catch(console.warn);
  };

  const keepingTheEndInView = (change) => {
    const atEnd = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 60;
    change();
    if (atEnd) scroller.scrollTop = scroller.scrollHeight;
  };

  const stopTyping = () => {
    typing.hidden = true;
    typed.textContent = "";
  };

  const append = async (event) => {
    if (document.getElementById(`evento-${event.id}`)) return;
    const html = await fetchPage(`${log.dataset.events}/${event.id}/fragment`);
    const entry = parse(html).querySelector("li");
    keepingTheEndInView(() => {
      if (event.kind === "agent.message") stopTyping(); // the kept, redacted text replaces it
      if (!entry) return;
      const list = document.getElementById(log.id);
      list.querySelector(".empty")?.remove();
      list.append(document.adoptNode(entry));
    });
  };

  const live = log.dataset.live.split(" ");

  const open = () => {
    const onOpen = () => later(async () => {
      const page = parse(await fetchPage(log.dataset.from));
      const fresh = page.getElementById(log.id);
      const current = document.getElementById(log.id);
      for (const details of current.querySelectorAll("details[open][id]")) {
        const same = page.getElementById(details.id);
        if (same) same.open = true;
      }
      if (!fresh || fresh.isEqualNode(asSent(current))) return;
      keepingTheEndInView(() => current.replaceWith(document.adoptNode(fresh)));
    });
    const onEvent = (event) => {
      if (live.includes(event.kind)) later(() => append(event));
      if (event.kind === "turn.finished" || event.kind === "turn.failed") later(stopTyping);
      if (event.kind === "stream.message") {
        later(() => keepingTheEndInView(() => {
          typing.hidden = false;
          typed.append(event.payload.text);
        }));
      }
    };
    stop = listen(log.dataset.events, { onOpen, onEvent });
  };

  // Browsers allow six connections per server: hidden tabs give theirs back.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stop?.();
      stop = null;
      later(stopTyping);
    } else if (!stop) {
      open();
    }
  });

  scroller.scrollTop = scroller.scrollHeight;
  if (!document.hidden) open();
}

// --- the screen --------------------------------------------------------------------------------

// Pictures are read like everything else, with the token, which no <img> can send; and the
// policy of our pages would not let one show what was read. So they are painted on canvases.
const pictures = new WeakMap(); // canvas -> what was painted on it

async function paint(canvas) {
  const response = await request(canvas.dataset.picture);
  if (!response.ok) {
    const gone = document.createElement("p");
    gone.className = "hint";
    gone.dataset.added = "";
    gone.textContent = "Esta imagem não está mais disponível.";
    canvas.hidden = true;
    canvas.after(gone);
    return;
  }
  const picture = await createImageBitmap(await response.blob());
  canvas.width = picture.width;
  canvas.height = picture.height;
  pictures.set(canvas, picture);
  canvas.getContext("2d").drawImage(picture, 0, 0);
  if (canvas.id === "captura" && document.hidden) noteInTitle("(captura pronta) ");
}

// The server forgets the whole picture after a while, and so does the page, by the clock.
const deadlines = new WeakMap(); // marking view -> when it is over

function dropExpired() {
  const view = document.getElementById("marcar");
  if (!view) return;
  if (!deadlines.has(view)) deadlines.set(view, Date.now() + Number(view.dataset.seconds) * 1000);
  if (Date.now() < deadlines.get(view)) return;
  for (const canvas of view.parentElement.querySelectorAll("canvas")) {
    pictures.get(canvas)?.close();
    canvas.width = canvas.height = 0;
  }
  const gone = document.createElement("p");
  gone.className = "notice warn";
  gone.setAttribute("role", "status");
  gone.textContent = "A captura expirou. Capture a tela de novo.";
  view.replaceWith(gone);
  document.getElementById("recorte")?.remove();
  document.getElementById("desistir")?.remove();
}

setInterval(dropExpired, 1000);
document.addEventListener("visibilitychange", dropExpired);

new MutationObserver(() => {
  dropExpired(); // starts the clock of a view as soon as it is there
  for (const canvas of document.querySelectorAll("canvas[data-picture]")) {
    if (pictures.has(canvas)) continue;
    pictures.set(canvas, null);
    paint(canvas).catch(console.warn);
  }
}).observe(document.documentElement, { childList: true, subtree: true });

// As the server sent it: without what painting a picture changed in the element.
function asSent(element) {
  const copy = element.cloneNode(true);
  copy.querySelectorAll("[data-added]").forEach((added) => added.remove());
  for (const canvas of copy.querySelectorAll("canvas[data-picture]")) {
    for (const name of ["width", "height", "hidden"]) canvas.removeAttribute(name);
  }
  return copy;
}

const SIDES = ["x", "y", "width", "height"];

// The numbers are the selection: dragging fills them in, and the picture shows what they say.
function showSelection(canvas) {
  const picture = pictures.get(canvas);
  if (!picture) return;
  const [x, y, width, height] = SIDES.map((name) => Number(canvas.form.elements[name].value));
  const pen = canvas.getContext("2d");
  pen.drawImage(picture, 0, 0);
  if (width > 0 && height > 0) {
    pen.fillStyle = "rgb(0 0 0 / 55%)";
    const outside = new Path2D();
    outside.rect(0, 0, canvas.width, canvas.height);
    outside.rect(x, y, width, height);
    pen.fill(outside, "evenodd");
    pen.lineWidth = 2 * (canvas.width / canvas.clientWidth || 1);
    pen.strokeStyle = "white";
    pen.strokeRect(x, y, width, height);
    pen.setLineDash([pen.lineWidth * 3]);
    pen.strokeStyle = "black";
    pen.strokeRect(x, y, width, height);
    pen.setLineDash([]);
  }
}

// A preview is of the selection it was made from: it goes when that one changes.
const forgetPreview = () => document.getElementById("recorte")?.replaceChildren();

let dragging = null; // where the drag began

function pointOn(canvas, event) {
  const box = canvas.getBoundingClientRect();
  const within = (value, most) => Math.round(Math.min(Math.max(value, 0), 1) * most);
  return [
    within((event.clientX - box.left) / box.width, canvas.width),
    within((event.clientY - box.top) / box.height, canvas.height),
  ];
}

function selectTo(canvas, event) {
  const end = pointOn(canvas, event);
  const values = [0, 1].map((i) => Math.min(dragging[i], end[i]));
  values.push(...[0, 1].map((i) => Math.abs(dragging[i] - end[i])));
  SIDES.forEach((name, i) => { canvas.form.elements[name].value = values[i]; });
  forgetPreview();
  showSelection(canvas);
}

document.addEventListener("pointerdown", (event) => {
  const canvas = event.target;
  if (canvas.id !== "captura" || event.button !== 0 || !pictures.get(canvas)) return;
  event.preventDefault();
  canvas.form = canvas.closest("form");
  canvas.setPointerCapture(event.pointerId);
  dragging = pointOn(canvas, event);
});

document.addEventListener("pointermove", (event) => {
  if (dragging && event.target.id === "captura") selectTo(event.target, event);
});

document.addEventListener("pointerup", (event) => {
  if (!dragging || event.target.id !== "captura") return;
  selectTo(event.target, event);
  dragging = null;
  const { form } = event.target;
  if (form.checkValidity()) form.requestSubmit();
});

document.addEventListener("pointercancel", () => { dragging = null; });

document.addEventListener("input", (event) => {
  const canvas = event.target.closest("#marcar")?.querySelector("canvas");
  if (!canvas) return;
  canvas.form = canvas.closest("form");
  forgetPreview();
  showSelection(canvas);
});

// The countdown is the page's own: closing it leaves nothing that could capture. It goes by the
// clock, not by the ticks, which a hidden tab gets late and far apart.
let countdown = null; // the interval of the one in progress

function stopCountdown() {
  if (countdown === null) return;
  clearInterval(countdown);
  countdown = null;
  const line = document.getElementById("contagem");
  if (line) {
    line.hidden = true;
    line.querySelector("[role=status]").textContent = "";
  }
  noteInTitle("");
}

function countDown(seconds) {
  stopCountdown();
  const deadline = Date.now() + seconds * 1000;
  const tick = () => {
    const left = Math.ceil((deadline - Date.now()) / 1000);
    const line = document.getElementById("contagem");
    if (!line || left <= 0) {
      stopCountdown();
      document.getElementById("capturar")?.requestSubmit();
      return;
    }
    const said = `Captura em ${left} s. Traga para a frente o que quer mostrar.`;
    const status = line.querySelector("[role=status]");
    if (status.textContent === said) return; // so that it is announced once
    status.textContent = said;
    line.hidden = false;
    noteInTitle(`(${left} s) `);
  };
  countdown = setInterval(tick, 250);
  tick();
}

// The server gave leave to count: it refuses a click made by an agent.
document.addEventListener("htmx:afterRequest", (event) => {
  const seconds = event.target.dataset?.countdown;
  if (seconds && event.detail.xhr.status === 204) countDown(Number(seconds));
});

document.addEventListener("click", (event) => {
  if (event.target.closest("#contagem button")) stopCountdown();
});

// Capturing at once calls the countdown off: one capture for each click.
document.addEventListener("submit", (event) => {
  if (event.target.id === "capturar") stopCountdown();
}, true);

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && countdown === null) noteInTitle("");
});

// Leaving drops the whole picture at once; it would expire by itself anyway.
window.addEventListener("pagehide", () => {
  const open = document.querySelector("[data-discard]");
  if (open) request(open.dataset.discard, { method: "POST", keepalive: true });
});

// --- forms -------------------------------------------------------------------------------------

document.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  if (!event.target.matches("[data-submit-on-enter]")) return;
  event.preventDefault();
  if (event.target.value.trim()) event.target.form.requestSubmit();
});

document.addEventListener("change", (event) => {
  const name = event.target.dataset.selectAll;
  if (!name) return;
  for (const box of event.target.form.querySelectorAll(`input[name="${name}"]`)) {
    box.checked = event.target.checked;
  }
});

// A routine fired by an event only runs in the agent's queue: the other runner is put out of
// reach and the choice moves. What the other runner asks for goes with it, by CSS.
const EVENT_TRIGGERS = ["webhook", "after", "channel"];

document.addEventListener("change", (event) => {
  const trigger = event.target;
  if (trigger.name !== "schedule_kind") return;
  const runner = trigger.form.elements.runner;
  const byEvent = EVENT_TRIGGERS.includes(trigger.value);
  runner.querySelector("option[value=print]").disabled = byEvent;
  if (byEvent) runner.value = "queue";
});

// Every send shows on the button that made it, and is not made twice while it is on its way.
const busyButtons = (root) => root.querySelectorAll("button[data-busy]");

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (busyButtons(form).length) {
    event.preventDefault();
    event.stopImmediatePropagation(); // before htmx, which listens on the form itself
    return;
  }
  (event.submitter ?? form.querySelector("button"))?.setAttribute("data-busy", "");
}, true);

const rest = (root) => busyButtons(root).forEach((button) => button.removeAttribute("data-busy"));

// A form that is still there after the answer (a refusal, an error) can be sent again.
document.addEventListener("htmx:afterRequest", (event) => rest(event.target));
window.addEventListener("pageshow", () => rest(document));

document.addEventListener("htmx:beforeRequest", () => notice().replaceChildren());

document.addEventListener("htmx:responseError", (event) => {
  const { status } = event.detail.xhr;
  if (isRefusal(status)) askForTheLink();
  else warn(`O SantoBot não conseguiu atender ao pedido (erro ${status}).`);
});

const warnOfSilence = () =>
  warn("O SantoBot não respondeu. Confira se ele ainda está aberto no terminal.");

document.addEventListener("htmx:sendError", warnOfSilence);

// --- start -------------------------------------------------------------------------------------

// The page for this address, or null if no token opens it. One that came in the address is only
// kept once it works: any site can link to us with a made-up one.
async function loadPage() {
  for (const candidate of [given, localStorage.getItem(KEPT)]) {
    if (!candidate) continue;
    token = candidate;
    const response = await request(location.href);
    if (isRefusal(response.status)) continue;
    localStorage.setItem(KEPT, token);
    return response;
  }
  return null;
}

async function start() {
  const response = await loadPage();
  if (!response) return askForTheLink();
  const text = await response.text();
  if (!response.headers.get("Content-Type")?.startsWith("text/html")) return warn(text);
  const page = parse(text);
  title = page.title;
  document.title = title;
  document.body.className = page.body.className; // the loading page has a layout of its own
  document.body.replaceChildren(...page.body.childNodes);
  htmx.process(document.body);
  const conversation = document.getElementById("historico");
  if (conversation) followConversation(conversation);
  followServer();
  // Shown, never focused: a Space or Enter still being typed must not capture the screen.
  document.querySelector("[data-highlight]")?.scrollIntoView({ block: "center" });
  showPendingInTitle();
  showPermission();
}

start().catch((error) => {
  console.warn(error);
  warnOfSilence();
});
