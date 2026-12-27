// What the GNOME and Plasma toggles share: when to run twinfi, and how its answers read.
// Nothing here needs a desktop, so tests/unit/test_panel.py runs it with node or gjs.
// Plasma's QML engine reads it too: that is ES2016 with `?.` and `??`, so no `catch {` or #private.

// The one the polkit rule names, not the first in $PATH. install.sh puts its prefix here.
const TWINFI = '/usr/bin/twinfi';
const EVERYDAY = '/usr/bin/twinfi-everyday';  // after `twinfi no-password on`, polkit doesn't ask for it

const APP = 'com.github.twinfi.Gtk';
const UNAVAILABLE = 'Status unavailable';
const WORKING = {start: 'Starting…', stop: 'Stopping…'};
const FAILED = {start: "Couldn't start the hotspot", stop: "Couldn't stop the hotspot"};

// What `twinfi status --json` said: {on, name, devices, asks}, or null if it can't be read.
export function readStatus(code, stdout) {
    try {
        const {active, hotspot, clients, without_asking} = JSON.parse(stdout);
        if (code !== 0 || typeof active !== 'boolean')
            return null;
        const asks = without_asking !== true;
        return active ? {on: true, name: hotspot.ssid, devices: clients.length, asks} : {on: false, asks};
    } catch (e) {
        return null;
    }
}

// The words and icon for a status from readStatus(). `busy` is 'start', 'stop' or ''.
export function view(status, busy) {
    const on = status?.on ?? false;
    const devices = on && (status.devices === 1 ? '1 device' : `${status.devices} devices`);
    const words = WORKING[busy] ?? (status ? 'Off' : UNAVAILABLE);
    const idle = on && !busy;
    return {
        on,
        busy: Boolean(busy),
        icon: `${APP}${status ? on ? '' : '-off' : '-error'}-symbolic`,
        name: on ? status.name : 'Hotspot',
        // The tile is narrow: the count first, so a long name doesn't push it out.
        tile: idle ? status.devices ? `${devices} · ${status.name}` : status.name : words,
        detail: idle ? `${status.devices ? devices : 'No devices'} connected` : words,
    };
}

// The error in what a command said, with the hints under it: which method can't be used, and why,
// is only there. Without an error, the first line.
function firstError(text) {
    // eslint-disable-next-line no-control-regex
    const lines = text.replace(/\x1b\[[0-9;]*m/g, '').split('\n').filter(line => /[^✘⚠\s]/.test(line));
    if (!lines.length)
        return 'Unknown error';
    const start = Math.max(lines.findIndex(line => /^\s*✘/.test(line)), 0);
    const words = [lines[start].trim().replace(/^[✘⚠ ]+/, '').slice(0, 200)];
    for (let i = start + 1; i < lines.length && /^ {4}/.test(lines[i]); i++)
        words.push(lines[i].trim().replace(/^→ */, ''));
    return words.join(' ').slice(0, 400);
}

// Why `pkexec twinfi …` failed, in the app's words (twinfi_gui/backend.py);
// '' if it didn't, or if the user closed the password dialog.
export function failure(code, stdout, stderr) {
    if (code === 0)
        return '';
    if (!stdout) {
        const reason = stderr.toLowerCase();
        if (reason.includes('no authentication agent'))
            return 'No polkit authentication agent is running. Start one (e.g. polkit-gnome) or use the terminal.';
        if (code === 126)
            return '';
        if (code === 127 && (reason.includes('authoriz') || !reason.trim()))
            return 'Not authorized.';
    }
    return firstError(stderr || stdout);
}

// The hotspot as a toggle. The desktop gives three functions:
//   run(argv, done)       run a command without waiting; then done(code, stdout, stderr)
//   show(view)            draw a view()
//   notify(title, text)   tell what went wrong
export class Hotspot {
    constructor({run, show, notify}) {
        this._run = run;
        this._show = show;
        this._notify = notify;
        this._status = undefined;  // not read yet
        this._busy = '';
        this._acting = false;  // pkexec runs
        this._reading = false;
        this._again = false;  // something changed since the read began
        this._closed = false;
    }

    // Read the status when nothing says it changed: the devices may have.
    poll() {
        if (!this._reading)
            this.refresh();
    }

    // Something changed: read the status, again if a read is under way.
    refresh() {
        if (this._closed)
            return;
        if (this._reading) {
            this._again = true;
            return;
        }
        this._reading = true;
        this._run([TWINFI, 'status', '--json'], (code, stdout) => {
            this._reading = false;
            if (this._again) {
                this._again = false;
                this.refresh();
                return;
            }
            this._status = readStatus(code, stdout);
            if (!this._acting)
                this._busy = '';
            this._draw();
        });
    }

    toggle() {
        // Without a status, a click could stop what it was meant to start.
        if (this._closed || this._busy || this._status === undefined)
            return;
        if (this._status === null) {
            this.refresh();
            return;
        }
        const action = this._status.on ? 'stop' : 'start';
        this._busy = action;
        this._acting = true;
        this._draw();
        this._run(['pkexec', this._status.asks ? TWINFI : EVERYDAY, action], (code, stdout, stderr) => {
            this._acting = false;
            const why = failure(code, stdout, stderr);
            if (why && !this._closed)
                this._notify(FAILED[action], why);
            this.refresh();  // ends the wait, with what is true now
        });
    }

    close() {
        this._closed = true;
    }

    _draw() {
        if (!this._closed)
            this._show(view(this._status, this._busy));
    }
}
