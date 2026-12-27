"use strict";
// The parts of the page behind the main one: a device's settings, the VPN, sites, usage, and so on.
const SVG = "http://www.w3.org/2000/svg";
let view = "main";
let shownDevice = "";
let refill = false; // fill the forms in again: a part was opened, or what was typed is saved
let usage = null;

// ── which part is open ──

function openView(name, device = "") {
  history.pushState({ name, device }, "");
  setView(name, device);
}

function setView(name, device = "") {
  view = name;
  shownDevice = device;
  for (const part of document.querySelectorAll("[data-view]")) part.hidden = part.dataset.view !== name;
  $("back").hidden = name === "main" || $("control").hidden;
  hideSecrets();
  $("slow-found").replaceChildren();
  refill = true;
  if (state) showMore();
  if (name === "usage") loadUsage();
  window.scrollTo(0, 0);
  const title = name === "main" ? null : document.querySelector(`[data-view="${name}"] h2`);
  if (title) { title.tabIndex = -1; title.focus({ preventScroll: true }); }
}

window.addEventListener("popstate", (event) => setView(event.state ? event.state.name : "main", event.state ? event.state.device : ""));
$("back").addEventListener("click", () => history.back());
for (const each of document.querySelectorAll("[data-open]")) each.addEventListener("click", () => openView(each.dataset.open));
history.replaceState(null, "");

// What the computer said, in the part that is open. Forms only when it opens or was saved, not while one types.
function showMore() {
  $("back").hidden = view === "main";
  $("vpn-brief").textContent = !state.vpn.on ? "Off" : state.vpn.up ? "On" : "On, but not connected";
  const count = state.sites.length;
  $("sites-brief").textContent = [count ? `${count} ${count === 1 ? "site" : "sites"}` : "", state.ads ? "Ads" : ""].filter(Boolean).join(" · ") || "None";
  $("services").replaceChildren(...state.services.map((each) => element("option", "")));
  state.services.forEach((each, n) => { $("services").children[n].value = each.title; });
  $("sites").replaceChildren(...state.sites.map((each) => siteRow(each)));
  $("ads-text").textContent = state.ads ? "Ads and trackers are blocked." : "Ads and trackers aren't blocked.";
  $("ads").textContent = state.ads ? "Stop blocking ads" : "Block ads";
  if (view === "device") showDevice();
  if (view === "vpn") showVpn();
  refill = false;
}

// ── one device ──

const short = (number) => (number === null ? "" : String(Math.round(number * 1000) / 1000));

function showDevice() {
  const device = state.devices.find((each) => each.mac === shownDevice && !each.blocked);
  if (!device) { say("The device isn't connected any more."); history.back(); return; }
  $("device-title").textContent = device.name;
  $("device-sites").replaceChildren(...device.sites.map((each) => siteRow(each, device.mac)));
  if (!refill) return;
  const values = { name: device.named, limit: short(device.limit_kbps && device.limit_kbps / 1000), cap: short(device.cap_mb === null ? null : device.cap_mb / 1000), time: short(device.screen_time && device.screen_time / 60) };
  for (const [key, value] of Object.entries(values)) {
    $(`device-${key}`).value = value;
    $(`device-${key}`).dataset.was = value;
  }
}

const SETTINGS = [["name", "name", 0], ["limit", "limit", 1000], ["cap", "cap", 1000], ["time", "screentime", 60]];

$("device-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const device = shownDevice;
  act(event.submitter || $("device-name"), async () => {
    let changed = false;
    for (const [key, action, times] of SETTINGS) {
      const field = $(`device-${key}`);
      const typed = field.value.trim();
      if (typed === field.dataset.was) continue;
      await ask("act", { device, action, value: typed && times ? String(Math.round(Number(typed) * times)) : typed });
      field.dataset.was = typed;
      changed = true;
    }
    refill = true;
    return { message: changed ? "Saved" : "Nothing was changed." };
  });
});

// ── sites and ads ──

function siteRow(each, device) {
  const item = document.createElement("li");
  const made = element("button", "Unblock");
  made.type = "button";
  made.setAttribute("aria-label", `Unblock ${each.title}`);
  made.addEventListener("click", () => act(made, () => ask("act", { action: "unblock_site", value: each.site, ...(device && { device }) })));
  item.append(element("div", each.title, "name"), made);
  return item;
}

function blockSite(event, field, device) {
  event.preventDefault();
  act(event.submitter || field, async () => {
    const said = await ask("act", { action: "block_site", value: field.value, ...(device && { device }) });
    field.value = "";
    return said;
  });
}

$("site-form").addEventListener("submit", (event) => blockSite(event, $("site")));
$("device-site-form").addEventListener("submit", (event) => blockSite(event, $("device-site"), shownDevice));
$("ads").addEventListener("click", () => act($("ads"), () => {
  if (!state.ads) say("Turning it on. The first time, a list is downloaded…");
  return ask("act", { action: state.ads ? "allow_ads" : "block_ads" });
}));

// ── VPN ──

function showVpn() {
  const vpn = state.vpn;
  $("vpn-text").textContent = !vpn.on && !vpn.any ? "This computer has no VPN. Add one there first: in the app, Settings."
    : vpn.up ? "Devices go through this computer's VPN." : vpn.on ? "Devices should go through the VPN, but it isn't connected: they have no internet until it is."
    : "Devices use this computer's own connection.";
  $("vpn-problem").textContent = vpn.problem || "";
  $("vpn-form").hidden = !vpn.on && !vpn.any;
  $("vpn-off").hidden = !vpn.on;
  $("vpn-save").textContent = vpn.on ? "Save" : "Turn it on";
  if (!refill) return;
  const chosen = new Map((vpn.devices || []).map((each) => [each.mac, each.name]));
  const offered = new Map([...state.devices.filter((each) => !each.blocked).map((each) => [each.mac, each.name]), ...chosen]);
  $("vpn-devices").replaceChildren(...[...offered].map(([mac, name]) => {
    const label = element("label", "", "pick");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.value = mac;
    box.checked = chosen.has(mac);
    label.append(box, name);
    return label;
  }));
  $(vpn.devices ? "vpn-only" : "vpn-all").checked = true;
  $("vpn-devices").hidden = !vpn.devices;
}

for (const each of ["vpn-all", "vpn-only"]) $(each).addEventListener("change", () => { $("vpn-devices").hidden = !$("vpn-only").checked; });
$("vpn-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const chosen = [...$("vpn-devices").querySelectorAll("input:checked")].map((each) => each.value);
  if ($("vpn-only").checked && !chosen.length) { say("Choose a device first."); return; }
  setVpn($("vpn-save"), $("vpn-only").checked ? { action: "vpn_only", value: chosen.join(",") } : { action: "vpn_all" });
});
$("vpn-off").addEventListener("click", () => setVpn($("vpn-off"), { action: "vpn_off" }));

function setVpn(pressed, how) {
  act(pressed, async () => {
    const said = await ask("act", how);
    refill = true;
    return said;
  });
}

// ── usage ──

const sum = (numbers) => numbers.reduce((all, each) => all + each, 0);
const dayName = (day) => new Date(`${day}T12:00`).toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" });

async function loadUsage() {
  $("usage-some").hidden = $("usage-none").hidden = true;
  try {
    usage = await ask("usage");
  } catch (error) { say(error.message); return; }
  const any = usage.devices.length > 0;
  $("usage-some").hidden = !any;
  $("usage-none").hidden = any;
  if (!any) return;
  $("usage-of").replaceChildren(...["Every device", ...usage.devices.map((each) => each.name)].map((name, n) => {
    const choice = element("option", name);
    choice.value = n;
    return choice;
  }));
  $("usage-table").replaceChildren(...usage.devices.map((each) => {
    const line = document.createElement("tr");
    const name = element("th", each.name);
    name.scope = "row";
    line.append(name, ...[1, 7, 30].map((days) => element("td", size(sum(each.bytes.slice(-days))) || "–")));
    return line;
  }));
  $("usage-ends").children[0].textContent = dayName(usage.days[0]);
  $("usage-ends").children[1].textContent = "Today";
  showChart();
}

function showChart() {
  const of = Number($("usage-of").value);
  const used = usage.days.map((_, at) => (of ? usage.devices[of - 1].bytes[at] : sum(usage.devices.map((each) => each.bytes[at]))));
  const most = Math.max(...used, 1);
  const chart = document.createElementNS(SVG, "svg");
  const wide = 10;
  const high = 100;
  chart.setAttribute("viewBox", `0 0 ${used.length * wide} ${high}`);
  chart.setAttribute("preserveAspectRatio", "none");
  chart.setAttribute("role", "img");
  chart.setAttribute("aria-label", `${size(sum(used)) || "Nothing"} in ${used.length} days, at most ${size(most)} in one`);
  const bars = used.map((bytes, at) => {
    const bar = document.createElementNS(SVG, "rect");
    const tall = bytes ? Math.max((bytes / most) * high, 2) : 0.6;
    for (const [key, value] of Object.entries({ x: at * wide + 1, y: high - tall, width: wide - 2, height: tall })) bar.setAttribute(key, value);
    return bar;
  });
  chart.append(...bars);
  const choose = (at) => {
    bars.forEach((bar, n) => bar.classList.toggle("chosen", n === at));
    $("usage-day").textContent = `${at === used.length - 1 ? "Today" : dayName(usage.days[at])}: ${size(used[at]) || "nothing"}`;
  };
  const follow = (event) => {
    const box = chart.getBoundingClientRect();
    choose(Math.min(used.length - 1, Math.max(0, Math.floor(((event.clientX - box.left) / box.width) * used.length))));
  };
  chart.addEventListener("pointerdown", follow);
  chart.addEventListener("pointermove", follow);
  $("usage-chart").replaceChildren(chart);
  choose(used.length - 1);
}

$("usage-of").addEventListener("change", showChart);

// ── why it is slow ──

function checkSlow(pressed, speed) {
  $("slow-found").replaceChildren(element("p", speed ? "Measuring. This can take a minute…" : "Looking…", "card"));
  act(pressed, async () => {
    try {
      const found = await ask("slow", speed ? { action: "speed" } : {});
      const cards = found.findings.map((each) => {
        const card = element("div", "", "card");
        card.append(element("h3", each.title), element("p", each.detail, "dim"), element("p", each.fix));
        return card;
      });
      if (found.internet_mbps !== null) cards.unshift(element("p", `The internet connection does ${found.internet_mbps} Mbit/s now.`, "card"));
      if (found.problem) cards.unshift(element("p", found.problem, "card"));
      if (!found.findings.length) cards.push(element("p", "Nothing in the hotspot slows it down, as far as the computer can see.", "card"));
      $("slow-found").replaceChildren(...cards);
    } catch (error) {
      $("slow-found").replaceChildren();
      throw error;
    }
    return {};
  });
}
$("slow").addEventListener("click", () => checkSlow($("slow"), false));
$("slow-speed").addEventListener("click", () => checkSlow($("slow-speed"), true));

// ── restart and stop ──

$("power-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const pressed = event.submitter || $("power-again");
  const action = pressed.value === "stop" ? "stop" : "restart";
  act(pressed, async () => {
    const password = $("power-again").value;
    $("power-again").value = "";
    await ask("power", { action, password });
    quietUntil = Date.now() + 10000;
    $("control").hidden = $("logout").hidden = $("back").hidden = true;
    $("ended").textContent = action === "stop" ? "The hotspot is off. Start it again at the computer."
      : "The hotspot restarts. When this phone is back on it, log in again.";
    $("ended").hidden = false;
    return {};
  });
});
