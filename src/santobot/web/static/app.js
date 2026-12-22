// Live updates. All HTML comes rendered and escaped from the server; text that arrives in
// events is only ever inserted as text.
"use strict";

const notice = document.getElementById("aviso");

function warn(message) {
  const line = document.createElement("p");
  line.className = "notice error";
  line.textContent = message;
  notice.replaceChildren(line);
}

async function fetchPage(url) {
  const response = await fetch(url);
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

const title = document.title;

function showPendingInTitle() {
  const count = Number(document.getElementById("pendentes")?.dataset.count ?? 0);
  document.title = count ? `(${count}) ${title}` : title;
}

const followers = () => [...document.querySelectorAll("[data-refresh]")];

function followServer() {
  const source = new EventSource("/events");
  // Also after a reconnection: whatever happened in between is in the pages, not in the stream.
  source.addEventListener("open", () => followers().forEach((element) => refreshSoon(element.id)));
  const kinds = new Set(followers().flatMap((element) => element.dataset.refresh.split(" ")));
  for (const kind of kinds) {
    source.addEventListener(kind, (message) => {
      const event = JSON.parse(message.data);
      for (const element of followers()) {
        const follows = element.dataset.refresh.split(" ").includes(kind);
        const agent = element.dataset.agent;
        if (follows && (!agent || agent === event.agent_id)) refreshSoon(element.id);
      }
    });
  }
}

// --- conversation ----------------------------------------------------------------------------

function followConversation(log) {
  const scroller = document.getElementById("rolagem");
  const typing = document.getElementById("digitando");
  const typed = typing.querySelector(".text");
  let source = null;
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

  const open = () => {
    source = new EventSource(log.dataset.events);
    source.addEventListener("open", () => later(async () => {
      const page = parse(await fetchPage(log.dataset.from));
      const fresh = page.getElementById(log.id);
      const current = document.getElementById(log.id);
      for (const details of current.querySelectorAll("details[open][id]")) {
        const same = page.getElementById(details.id);
        if (same) same.open = true;
      }
      if (!fresh || fresh.isEqualNode(current)) return;
      keepingTheEndInView(() => current.replaceWith(document.adoptNode(fresh)));
    }));
    for (const kind of log.dataset.live.split(" ")) {
      source.addEventListener(kind, (message) => {
        const event = JSON.parse(message.data);
        later(() => append(event));
        if (kind === "turn.finished" || kind === "turn.failed") later(stopTyping);
      });
    }
    source.addEventListener("stream.message", (message) => {
      const { text } = JSON.parse(message.data).payload;
      later(() => keepingTheEndInView(() => {
        typing.hidden = false;
        typed.append(text);
      }));
    });
  };

  // Browsers allow six connections per server: hidden tabs give theirs back.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      source?.close();
      source = null;
      later(stopTyping);
    } else if (!source) {
      open();
    }
  });

  scroller.scrollTop = scroller.scrollHeight;
  if (!document.hidden) open();
}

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

document.addEventListener("htmx:beforeRequest", () => notice.replaceChildren());

document.addEventListener("htmx:responseError", (event) => {
  const { status } = event.detail.xhr;
  warn(
    status === 401 || status === 403
      ? "Sua sessão terminou. Abra o SantoBot pelo link mostrado no terminal."
      : `O SantoBot não conseguiu atender ao pedido (erro ${status}).`,
  );
});

document.addEventListener("htmx:sendError", () => {
  warn("O SantoBot não respondeu. Confira se ele ainda está aberto no terminal.");
});

const conversation = document.getElementById("historico");
if (conversation) followConversation(conversation);
followServer();
showPendingInTitle();
