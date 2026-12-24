// The hotspot in GNOME's Quick Settings (GNOME 45 and later).

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Shell from 'gi://Shell';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';

import {Hotspot} from './logic.mjs';

const STATE = '/run/twinfi/state.json';  // written at every start, stop and change
const POLL_SECONDS = 5;  // while Quick Settings is open: devices come and go without a word in STATE

const HotspotToggle = GObject.registerClass(
class HotspotToggle extends QuickSettings.QuickMenuToggle {
    constructor() {
        super({title: 'Hotspot'});
        this.menu.addAction('Open twinfi', () => this._openApp());
        this.menu.addAction('Settings', () => this._openApp('settings'));
    }

    showView({on, icon, name, tile, detail}) {
        this.set({checked: on, iconName: icon, subtitle: tile});
        this.menu.setHeader(icon, name, detail);
    }

    // `action`: one of the desktop entry's, else the app's window.
    _openApp(action) {
        const app = Shell.AppSystem.get_default().lookup_app('com.github.twinfi.Gtk.desktop');
        if (!app)
            Main.notifyError('Hotspot', "The twinfi app isn't installed.");
        else if (action)
            app.app_info.launch_action(action, global.create_app_launch_context(0, -1));
        else
            app.activate();
        Main.overview.hide();
        Main.panel.closeQuickSettings();
    }
});

const HotspotIndicator = GObject.registerClass(
class HotspotIndicator extends QuickSettings.SystemIndicator {
    constructor() {
        super();
        this._icon = this._addIndicator();
        this._icon.visible = false;
        this.toggle = new HotspotToggle();
        this.quickSettingsItems.push(this.toggle);
    }

    showView(view) {
        this._icon.set({visible: view.on, iconName: view.icon});
        this.toggle.showView(view);
    }

    destroy() {
        this.quickSettingsItems.forEach(item => item.destroy());
        super.destroy();
    }
});

export default class TwinfiExtension extends Extension {
    enable() {
        this._cancellable = new Gio.Cancellable();
        this._indicator = new HotspotIndicator();
        this._hotspot = new Hotspot({
            run: (argv, done) => this._run(argv, done),
            show: view => this._indicator.showView(view),
            notify: (title, text) => Main.notifyError(title, text),
        });
        this._indicator.toggle.connect('clicked', () => this._hotspot.toggle());
        const panel = Main.panel.statusArea.quickSettings;
        panel.addExternalIndicator(this._indicator);

        this._monitor = Gio.File.new_for_path(STATE).monitor(Gio.FileMonitorFlags.NONE, null);
        this._monitor.connect('changed', () => this._hotspot.refresh());
        this._panelMenu = panel.menu;
        this._openId = this._panelMenu.connect('open-state-changed', (_menu, open) => this._poll(open));
        this._hotspot.refresh();
    }

    disable() {
        this._hotspot.close();
        this._hotspot = null;
        this._cancellable.cancel();
        this._cancellable = null;
        this._stopPolling();
        this._panelMenu.disconnect(this._openId);
        this._panelMenu = null;
        this._monitor.cancel();
        this._monitor = null;
        this._indicator.destroy();
        this._indicator = null;
    }

    _poll(open) {
        this._stopPolling();
        if (!open)
            return;
        this._hotspot.poll();
        this._pollId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, POLL_SECONDS, () => {
            this._hotspot.poll();
            return GLib.SOURCE_CONTINUE;
        });
    }

    _stopPolling() {
        if (this._pollId)
            GLib.source_remove(this._pollId);
        this._pollId = 0;
    }

    _run(argv, done) {
        const flags = Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE;
        try {
            const process = Gio.Subprocess.new(argv, flags);
            process.communicate_utf8_async(null, this._cancellable, (_process, result) => {
                try {
                    const [, stdout, stderr] = process.communicate_utf8_finish(result);
                    done(process.get_if_exited() ? process.get_exit_status() : -1, stdout, stderr);
                } catch (e) {
                    if (!e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                        done(-1, '', e.message);
                }
            });
        } catch (e) {  // the command isn't there
            done(-1, '', e.message);
        }
    }
}
