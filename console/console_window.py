#!/usr/bin/env python3
"""Tech Head Console in a plain GTK window (WebKitGTK), used when Chrome is not installed.

Requires the system python3 with PyGObject and gir1.2-webkit2-4.1.

    console_window.py [URL]    default http://127.0.0.1:$TH_WEB_PORT

Keys: F11 full screen, Ctrl+R / F5 reload, Ctrl+= / Ctrl+- / Ctrl+0 zoom.
"""
import os
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, GLib, Gtk, WebKit2  # noqa: E402

URL = sys.argv[1] if len(sys.argv) > 1 else f"http://127.0.0.1:{os.environ.get('TH_WEB_PORT', '8770')}"
ICON = Path(__file__).resolve().parent / "console-icon.svg"
DOWNLOADS = Path(GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or Path.home() / "Downloads")


def main():
    GLib.set_prgname("TechHeadConsole")  # matches StartupWMClass in the .desktop file
    GLib.set_application_name("Tech Head Console")

    win = Gtk.Window(title="Tech Head Console")
    if ICON.exists():
        try:
            win.set_icon_from_file(str(ICON))
        except GLib.Error:
            pass

    screen = Gdk.Screen.get_default()
    geo = screen.get_display().get_primary_monitor() or screen.get_display().get_monitor(0)
    area = geo.get_workarea() if geo else None
    win.set_default_size(min(1500, area.width) if area else 1500, min(950, area.height) if area else 950)
    win.maximize()

    ctx = WebKit2.WebContext.get_default()
    ctx.set_cache_model(WebKit2.CacheModel.DOCUMENT_VIEWER)  # no page cache, so a new build loads
    view = WebKit2.WebView.new_with_context(ctx)
    s = view.get_settings()
    s.set_enable_fullscreen(True)
    s.set_media_playback_requires_user_gesture(False)
    s.set_enable_developer_extras(bool(os.environ.get("TH_CONSOLE_DEVTOOLS")))
    s.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.ON_DEMAND)

    # WebKitGTK drops downloads unless a destination is set
    def on_download(_ctx, download):
        def decide(dl, suggested):
            DOWNLOADS.mkdir(parents=True, exist_ok=True)
            target = DOWNLOADS / (suggested or "recording.mp4")
            dl.set_destination(target.as_uri())
            return True
        download.connect("decide-destination", decide)
    ctx.connect("download-started", on_download)

    # new-window links open in the default browser
    def on_policy(_view, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            Gtk.show_uri_on_window(win, uri, Gdk.CURRENT_TIME)
            decision.ignore()
            return True
        return False
    view.connect("decide-policy", on_policy)

    def on_key(_w, ev):
        ctrl = ev.state & Gdk.ModifierType.CONTROL_MASK
        key = Gdk.keyval_name(ev.keyval)
        if key == "F11":
            win.unfullscreen() if win.get_window().get_state() & Gdk.WindowState.FULLSCREEN else win.fullscreen()
        elif ctrl and key in ("r", "R", "F5") or key == "F5":
            view.reload_bypass_cache()
        elif ctrl and key in ("equal", "plus", "KP_Add"):
            view.set_zoom_level(min(2.0, view.get_zoom_level() + 0.1))
        elif ctrl and key in ("minus", "KP_Subtract"):
            view.set_zoom_level(max(0.5, view.get_zoom_level() - 0.1))
        elif ctrl and key in ("0", "KP_0"):
            view.set_zoom_level(1.0)
        else:
            return False
        return True
    win.connect("key-press-event", on_key)

    win.add(view)
    win.connect("destroy", Gtk.main_quit)
    view.load_uri(URL)
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
