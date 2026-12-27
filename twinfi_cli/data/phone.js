"use strict";
// Everything a device calls itself is put in as text, never as HTML.
const $ = (id) => document.getElementById(id);
const EVERY_MS = 5000;
let busy = false;
let timer = 0;
let messageTimer = 0;
let state = null; // what the computer said last
let quietUntil = 0; // while the hotspot goes down, nothing is asked

function say(text) {
  $("message").textContent = text;
  clearTimeout(messageTimer);
  if (text) messageTimer = setTimeout(() => say(""), 6000);
}

async function ask(what, body = {}) {
  let response;
  try {
    response = await fetch(`/api/${what}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch {
    throw new Error("The computer doesn't answer. Is this phone still on the hotspot?");
  }
  const answer = await response.json().catch(() => ({}));
  if (response.ok) return answer;
  if (response.status === 401 && what !== "login") showLogin();
  throw new Error(answer.error || "It didn't work.");
}

function showLogin() {
  $("control").hidden = $("logout").hidden = $("back").hidden = $("ended").hidden = true;
  $("login").hidden = false;
  $("ssid").textContent = "twinfi";
  $("summary").textContent = "Your hotspot";
  hideSecrets();
}

function size(bytes) {
  if (!bytes) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = 0;
  while (bytes >= 1000 && n < units.length - 1) { bytes /= 1000; n += 1; }
  return `${bytes.toFixed(n > 2 ? 1 : 0)} ${units[n]}`;
}

function element(kind, text, name = "") {
  const made = document.createElement(kind);
  made.textContent = text;
  made.className = name;
  return made;
}

function button(text, device, action, danger = false) {
  const made = element("button", text, danger ? "danger" : "");
  made.type = "button";
  made.setAttribute("aria-label", `${text} ${device.name}`);
  made.dataset.key = `${action} ${device.mac}`;
  made.addEventListener("click", () => {
    if (action === "block" && !confirm(`Block ${device.name}? It can't join the hotspot until you unblock it.`)) return;
    act(made, () => ask("act", { action, device: device.mac }));
  });
  return made;
}

function row(device) {
  const item = document.createElement("li");
  const about = document.createElement("div");
  const details = [
    device.you ? "This phone" : "", device.resumable ? "Paused: no internet" : "",
    device.paused && !device.resumable ? "No internet now: its downtime, screen time or group" : "",
    device.guest ? "On the guest network" : "", size(device.used_bytes) && `${size(device.used_bytes)} used`,
  ].filter(Boolean).join(" · ");
  const name = device.blocked ? element("div", "", "") : element("button", "", "open");
  name.append(element("span", device.name, "name"), element("span", details, "detail"));
  if (!device.blocked) {
    name.type = "button";
    name.setAttribute("aria-label", `Settings of ${device.name}`);
    name.dataset.key = `open ${device.mac}`;
    name.addEventListener("click", () => openView("device", device.mac));
  }
  about.append(name);
  item.append(about);
  const buttons = element("div", "", "buttons");
  if (device.blocked) buttons.append(button("Unblock", device, "unblock"));
  else if (!device.you) {
    buttons.append(device.resumable ? button("Resume", device, "resume") : button("Pause", device, "pause"));
    buttons.append(button("Block", device, "block", true));
  }
  item.append(buttons);
  return item;
}

function show(now) {
  state = now;
  $("login").hidden = $("ended").hidden = true;
  $("control").hidden = $("logout").hidden = false;
  const here = state.devices.filter((device) => !device.blocked);
  const blocked = state.devices.filter((device) => device.blocked);
  $("ssid").textContent = state.ssid || "Hotspot off";
  const count = `${here.length} ${here.length === 1 ? "device" : "devices"}`;
  $("summary").textContent = [count, size(state.used_bytes) && `${size(state.used_bytes)} used`].filter(Boolean).join(" · ");
  const focused = document.activeElement && document.activeElement.dataset.key;
  $("devices").replaceChildren(...here.map(row));
  $("blocked").replaceChildren(...blocked.map(row));
  $("blocked-part").hidden = !blocked.length;
  if (focused) {
    const again = [...document.querySelectorAll("button[data-key]")].find((each) => each.dataset.key === focused);
    if (again) again.focus();
  }
  $("share-part").hidden = !state.ssid;
  if (!state.ssid) hideShare();
  $("share-text").textContent = `Let another device join “${state.ssid}”.`;
  $("guest-text").textContent = state.guest
    ? `Guests join “${state.guest}”: they reach the internet, not your devices.`
    : "Guests can have a network of their own, apart from your devices.";
  $("guest").dataset.on = state.guest ? "yes" : "";
  $("guest-off").hidden = !state.guest;
  if (!state.guest) hideJoin("guest");
  nameGuestButton();
  showMore();
}

function nameGuestButton() {
  $("guest").textContent = !$("guest").dataset.on ? "Turn on the guest network" : $("guest-join").hidden ? "Add a guest" : "Hide";
}

// "guest" or "share": what a device joins the guest network or the hotspot with.
function hideJoin(part) {
  $(`${part}-join`).hidden = true;
  $(`${part}-code`).replaceChildren();
  $(`${part}-ssid`).textContent = $(`${part}-password`).textContent = "";
}

function showJoin(part, join, label) {
  $(`${part}-ssid`).textContent = join.ssid;
  $(`${part}-password`).textContent = join.password;
  $(`${part}-code`).replaceChildren(...(join.qr ? [draw(join.qr, label)] : []));
  $(`${part}-join`).hidden = false;
}

function hideShare() {
  hideJoin("share");
  $("share-ask").hidden = true;
  $("share-again").value = "";
  $("share").textContent = "Share the Wi-Fi";
}

function hideSecrets() {
  hideShare();
  hideJoin("guest");
  nameGuestButton();
  $("power-again").value = "";
}

function draw(rows, label) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${rows.length} ${rows.length}`);
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", label);
  svg.setAttribute("shape-rendering", "crispEdges");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", rows.map((line, y) => [...line].map((dark, x) => (dark === "1" ? `M${x} ${y}h1v1h-1z` : "")).join("")).join(""));
  svg.append(path);
  return svg;
}

async function guest() {
  if (!$("guest").dataset.on) return ask("guest_on");
  if ($("guest-join").hidden) {
    showJoin("guest", await ask("guest"), "QR code to join the guest network");
  } else hideJoin("guest");
  nameGuestButton();
  return {};
}

async function act(pressed, work) {
  busy = true;
  pressed.disabled = true;
  try {
    say((await work()).message || "");
  } catch (error) {
    say(error.message);
  }
  pressed.disabled = false;
  busy = false;
  await refresh();
}

async function refresh() {
  clearTimeout(timer);
  if (!busy && !document.hidden && Date.now() > quietUntil) {
    try {
      const now = await ask("status");
      if (!busy) show(now);
    } catch (error) {
      if ($("login").hidden && $("ended").hidden) say(error.message);
    }
  }
  if ($("login").hidden) timer = setTimeout(refresh, EVERY_MS);
}

$("login").addEventListener("submit", (event) => {
  event.preventDefault();
  act(event.submitter || $("password"), async () => {
    try {
      await ask("login", { password: $("password").value });
      $("login").hidden = true;
    } finally {
      $("password").value = "";
    }
    return {};
  });
});
$("logout").addEventListener("click", () => act($("logout"), async () => { await ask("logout"); showLogin(); return {}; }));
$("share").addEventListener("click", () => {
  if (!$("share-ask").hidden || !$("share-join").hidden) { hideShare(); return; }
  $("share-ask").hidden = false;
  $("share").textContent = "Hide";
  $("share-again").focus();
});
$("share-ask").addEventListener("submit", (event) => {
  event.preventDefault();
  act(event.submitter || $("share-again"), async () => {
    try {
      const join = await ask("join", { password: $("share-again").value });
      if (document.hidden || $("share-ask").hidden) return {}; // hidden meanwhile
      showJoin("share", join, "QR code to join the hotspot");
      $("share-ask").hidden = true;
    } finally {
      $("share-again").value = "";
    }
    return {};
  });
});
$("guest").addEventListener("click", () => act($("guest"), guest));
$("guest-off").addEventListener("click", () => {
  if (confirm("Turn the guest network off? Guests go offline.")) act($("guest-off"), () => ask("act", { action: "guest_off" }));
});
document.addEventListener("visibilitychange", () => { if (document.hidden) hideSecrets(); else refresh(); });
window.addEventListener("DOMContentLoaded", refresh); // both scripts are there then
