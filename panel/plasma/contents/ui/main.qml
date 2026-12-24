// The hotspot in a Plasma 6 panel or system tray.

import QtQuick
import QtQuick.Layouts
import Qt.labs.folderlistmodel

import org.kde.kirigami as Kirigami
import org.kde.notification
import org.kde.plasma.components as PlasmaComponents
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.extras as PlasmaExtras
import org.kde.plasma.plasma5support as Plasma5Support
import org.kde.plasma.plasmoid

import "logic.mjs" as Logic

PlasmoidItem {
    id: root

    property var view: Logic.view(null, "")
    readonly property var hotspot: new Logic.Hotspot({
        run: (argv, done) => commands.run(argv, done),
        show: view => root.view = view,
        notify: (title, text) => problem.tell(title, text)
    })

    Plasmoid.icon: view.icon
    Plasmoid.status: view.on || view.busy ? PlasmaCore.Types.ActiveStatus : PlasmaCore.Types.PassiveStatus
    toolTipMainText: view.name
    // Not how many devices: that is read only while the popup is open.
    toolTipSubText: view.on && !view.busy ? "On" : view.detail

    Plasmoid.contextualActions: [
        PlasmaCore.Action {
            text: "Open twinfi"
            icon.name: "com.github.twinfi.Gtk"
            onTriggered: root.openApp()
        }
    ]

    fullRepresentation: PlasmaExtras.Representation {
        Layout.minimumWidth: Kirigami.Units.gridUnit * 16
        Layout.preferredHeight: implicitHeight

        contentItem: ColumnLayout {
            RowLayout {
                spacing: Kirigami.Units.largeSpacing

                Kirigami.Icon {
                    source: root.view.icon
                    Layout.preferredWidth: Kirigami.Units.iconSizes.medium
                    Layout.preferredHeight: Kirigami.Units.iconSizes.medium
                }
                ColumnLayout {
                    spacing: 0

                    Kirigami.Heading {
                        text: root.view.name
                        level: 3
                        elide: Text.ElideRight
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                    }
                    PlasmaComponents.Label {
                        text: root.view.detail
                        opacity: 0.75
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                    }
                }
                PlasmaComponents.Switch {
                    checked: root.view.on
                    enabled: !root.view.busy
                    Accessible.name: "Hotspot"
                    onToggled: {
                        root.hotspot.toggle();
                        checked = Qt.binding(() => root.view.on);  // on once it is, not at the click
                    }
                }
            }
            RowLayout {
                PlasmaComponents.Button {
                    text: "Open twinfi"
                    icon.name: "window-new"
                    Layout.fillWidth: true
                    Layout.preferredWidth: 1  // both the same
                    onClicked: root.openApp()
                }
                PlasmaComponents.Button {
                    text: "Settings"
                    icon.name: "configure"
                    Layout.fillWidth: true
                    Layout.preferredWidth: 1  // both the same
                    onClicked: root.openApp("--settings")
                }
            }
            Item {
                Layout.fillHeight: true  // the system tray's popup is taller
            }
        }
    }

    function openApp(option = "") {
        // In the background, as a command that still runs isn't run again: another click then brings the window up.
        commands.start(`command -v twinfi-gtk && { twinfi-gtk ${option} >/dev/null 2>&1 & }`, code => {
            if (code !== 0)
                problem.tell("Hotspot", "The twinfi app isn't installed.");
        });
        root.expanded = false;
    }

    // Runs a command without waiting for it.
    Plasma5Support.DataSource {
        id: commands

        property var waiting: ({})
        property int count: 0

        engine: "executable"
        onNewData: (source, data) => {
            const done = waiting[source];
            delete waiting[source];
            disconnectSource(source);
            done?.(data["exit code"], data.stdout, data.stderr);
        }

        // The engine gives the command to a shell. Logic's are fixed words, nothing one would change.
        // It answers a command it ran just before with that one's output: the number makes each another.
        function run(argv, done) {
            count += 1;
            start(`${argv.join(" ")} # ${count}`, done);
        }

        function start(command, done) {
            waiting[command] = done;
            connectSource(command);
        }
    }

    Notification {
        id: problem

        componentName: "plasma_workspace"
        eventId: "warning"
        iconName: "com.github.twinfi.Gtk"

        function tell(what, why) {
            title = what;
            text = why.replace(/&/g, "&amp;").replace(/</g, "&lt;");  // it may hold markup
            sendEvent();
        }
    }

    // /run/twinfi/state.json is there while the hotspot runs. The first start since boot makes the directory, and one that isn't there can't be watched.
    Instantiator {
        active: run.count > 0 && run.indexOf("file:///run/twinfi") !== -1
        delegate: FolderListModel {
            folder: "file:///run/twinfi"
            nameFilters: ["state.json"]
            onCountChanged: root.hotspot.refresh()
        }
    }
    FolderListModel {
        id: run

        folder: "file:///run"
        showFiles: false
    }

    // Devices come and go, and settings change, without a word there.
    Timer {
        interval: 5000
        running: root.expanded
        repeat: true
        triggeredOnStart: true
        onTriggered: root.hotspot.poll()
    }

    Component.onCompleted: hotspot.refresh()
    Component.onDestruction: hotspot.close()
}
