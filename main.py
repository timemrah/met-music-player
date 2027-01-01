#!/usr/bin/env python3
"""Sade modern MP3 çalar — Debian 13 + GNOME (GTK4 + Libadwaita + GStreamer).

Özellikler:
- Klasörü pencereye sürükle-bırak -> içindeki mp3'ler playliste eklenir
- Tekli mp3 dosyaları da sürükle-bırak ile eklenebilir
- Çift tıklama ile çalma, sıra ile otomatik devam, karışık çalma modu
- Önceki / Oynat-Duraklat / Sonraki, süre çubuğu (seek)
- Çalarken gerçek spektrum verisiyle (60 FPS hedefli), peak tutuculu ekolayzer
- Playlist oturumlar arası saklanır (~/.config/mp3-player/playlist.json)
"""
import json
import os
import random
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gst", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gst, Gtk  # noqa: E402

try:
    from mutagen.mp3 import MP3
    from mutagen.id3 import ID3NoHeaderError
    HAS_MUTAGEN = True
except ImportError:
    HAS_MUTAGEN = False

APP_ID = "com.emrah.mp3player"
CONFIG_DIR = Path(GLib.get_user_config_dir()) / "mp3-player"
PLAYLIST_FILE = CONFIG_DIR / "playlist.json"


def fmt_time(seconds):
    """Saniyeyi m:ss veya h:mm:ss formatına çevirir."""
    if seconds is None or seconds < 0:
        return "--:--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def resolve_duration(path, info):
    """Xing başlığı bozuksa (0 süre) dosya boyutu/bit hızından tahmin eder."""
    length = getattr(info, "length", 0) or 0
    if length > 0:
        return float(length)
    bitrate = getattr(info, "bitrate", 0) or 0
    if bitrate > 0:
        try:
            return os.path.getsize(path) * 8 / bitrate
        except OSError:
            return None
    return None


def track_info(path):
    """MP3 dosyasından başlık ve süre bilgisini okur."""
    title = Path(path).stem
    duration = None
    if HAS_MUTAGEN:
        try:
            audio = MP3(path)
            if audio.info is not None:
                duration = resolve_duration(path, audio.info)
            tags = audio.tags
            if tags is not None:
                for key in ("TIT2", "TIT"):
                    if key in tags:
                        title = str(tags[key].text[0])
                        break
        except Exception:
            pass
    return title, duration


_SPEC_FLOOR_DB = -57.0
_SPEC_FALL_PER_SEC = 0.8


def spec_level(db, index, bands):
    """dB büyüklüğünü 0..1 çubuk seviyesine çevirir; tiz bantlara telafi uygular."""
    try:
        db = float(db)
    except (TypeError, ValueError):
        return 0.0
    if db <= _SPEC_FLOOR_DB + 1.0:
        return 0.0
    base = (db - _SPEC_FLOOR_DB) / -_SPEC_FLOOR_DB
    comp = 1.0 + 1.2 * (index / max(1, bands - 1))
    return max(0.0, min(1.0, base * comp))


def peak_step(peak, hold_until, level, now, dt, fall=_SPEC_FALL_PER_SEC):
    """Peak-hold: yükselince 0.5 sn tut, sonra yavaşça düş, çubuğa değince dur."""
    if level >= peak:
        return level, now + 0.5
    if now >= hold_until:
        return max(level, peak - fall * max(0.0, dt)), hold_until
    return peak, hold_until


_LOG_BARS = 28
_LOG_FMIN = 30.0
_LOG_FMAX = 16000.0
_LOG_NYQ = 22050.0
_LOG_LIN_BANDS = 2048


def _log_groups(lin_bands=_LOG_LIN_BANDS, bars=_LOG_BARS,
                fmin=_LOG_FMIN, fmax=_LOG_FMAX, nyq=_LOG_NYQ):
    edges = [fmin * (fmax / fmin) ** (b / bars) for b in range(bars + 1)]
    width = nyq / lin_bands
    groups = []
    for b in range(bars):
        idx = [k for k in range(lin_bands)
               if edges[b] <= (k + 0.5) * width < edges[b + 1]]
        if not idx:
            idx = [min(lin_bands - 1, max(0, int((edges[b] + edges[b + 1]) / 2 / width)))]
        groups.append(idx)
    return groups


_GROUPS_CACHE = {_LOG_LIN_BANDS: _log_groups()}


def log_rebin(mags):
    """Lineer bantları 28 logaritmik bara indirir (grup içi tepe değerle)."""
    mags = list(mags)
    n = len(mags)
    if n == _LOG_BARS:
        return mags
    grp = _GROUPS_CACHE.get(n)
    if grp is None:
        grp = _log_groups(lin_bands=n)
        _GROUPS_CACHE[n] = grp
    return [max(mags[k] for k in g) for g in grp]


_MPRIS_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek"><arg type="x" direction="in"/></method>
    <method name="SetPosition"><arg type="o" direction="in"/><arg type="x" direction="in"/></method>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="Rate" type="d" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""
_MPRIS_PATH = "/org/mpris/MediaPlayer2"
_MPRIS_ROOT = "org.mpris.MediaPlayer2"
_MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"


class MprisService:
    """GNOME bildirim alanı / kilit ekranı medya denetimi için MPRIS arayüzü."""

    def __init__(self, win):
        self.win = win
        self.conn = None
        self._last = None
        self.owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION, f"{_MPRIS_ROOT}.met_music_player",
            Gio.BusNameOwnerFlags.NONE, self._on_bus, None, None,
        )

    def _on_bus(self, conn, _name):
        self.conn = conn
        node = Gio.DBusNodeInfo.new_for_xml(_MPRIS_XML)
        for iface in node.interfaces:
            conn.register_object(
                _MPRIS_PATH, iface, self._on_call, self._on_get, self._on_set)

    def close(self):
        Gio.bus_unown_name(self.owner_id)

    def _status(self):
        if self.win.current < 0:
            return "Stopped"
        return "Playing" if self.win.playing else "Paused"

    def _metadata(self):
        w = self.win
        if not (0 <= w.current < len(w.playlist)):
            return {"mpris:trackid": GLib.Variant("o", "/org/mpris/MediaPlayer2/TrackList/NoTrack")}
        t = w.playlist[w.current]
        md = {
            "mpris:trackid": GLib.Variant("o", f"/com/emrah/mp3player/track/{w.current}"),
            "xesam:title": GLib.Variant("s", t["title"]),
            "xesam:url": GLib.Variant("s", Gst.filename_to_uri(t["path"])),
        }
        dur = int((t.get("duration") or 0) * 1_000_000)
        if dur:
            md["mpris:length"] = GLib.Variant("x", dur)
        return md

    def _props(self, iface):
        w = self.win
        has = bool(w.playlist)
        if iface == _MPRIS_ROOT:
            return {
                "CanQuit": GLib.Variant("b", True),
                "CanRaise": GLib.Variant("b", True),
                "HasTrackList": GLib.Variant("b", False),
                "Identity": GLib.Variant("s", "MET Music Player"),
                "DesktopEntry": GLib.Variant("s", APP_ID),
                "SupportedUriSchemes": GLib.Variant("as", ["file"]),
                "SupportedMimeTypes": GLib.Variant("as", ["audio/mpeg"]),
            }
        pos = w._position_sec()
        return {
            "PlaybackStatus": GLib.Variant("s", self._status()),
            "Metadata": GLib.Variant("a{sv}", self._metadata()),
            "Volume": GLib.Variant("d", w.player.get_property("volume")),
            "Position": GLib.Variant("x", int((pos or 0) * 1_000_000)),
            "Rate": GLib.Variant("d", 1.0),
            "MinimumRate": GLib.Variant("d", 1.0),
            "MaximumRate": GLib.Variant("d", 1.0),
            "CanGoNext": GLib.Variant("b", has),
            "CanGoPrevious": GLib.Variant("b", has),
            "CanPlay": GLib.Variant("b", has),
            "CanPause": GLib.Variant("b", has),
            "CanSeek": GLib.Variant("b", has),
            "CanControl": GLib.Variant("b", True),
        }

    def _on_get(self, _conn, _sender, _path, iface, prop):
        return self._props(iface).get(prop)

    def _on_set(self, _conn, _sender, _path, iface, prop, value):
        if iface == _MPRIS_PLAYER and prop == "Volume":
            self.win.player.set_property("volume", max(0.0, min(1.0, value.get_double())))
            return True
        return False

    def _on_call(self, _conn, _sender, _path, iface, method, params, inv):
        w = self.win
        if iface == _MPRIS_ROOT:
            if method == "Raise":
                w.present()
            elif method == "Quit":
                w.get_application().quit()
        else:
            if method == "Next":
                w.play_next(manual=True)
            elif method == "Previous":
                w.play_prev()
            elif method == "PlayPause":
                w.toggle_play()
            elif method == "Play" and not w.playing:
                w.toggle_play()
            elif method in ("Pause", "Stop") and w.playing:
                w.toggle_play()
            elif method == "Seek":
                pos = w._position_sec()
                if pos is not None:
                    self._seek_abs(pos * 1_000_000 + params.unpack()[0])
            elif method == "SetPosition":
                self._seek_abs(params.unpack()[1])
        inv.return_value(None)

    def _seek_abs(self, usec):
        ok, dur = self.win.player.query_duration(Gst.Format.TIME)
        if ok and dur > 0:
            self.win._seek_fraction(usec * 1000 / dur)

    def notify(self):
        """Durum/parça değişince GNOME'a bildir."""
        if self.conn is None:
            return
        state = (self._status(), self.win.current, len(self.win.playlist))
        if state == self._last:
            return
        self._last = state
        props = self._props(_MPRIS_PLAYER)
        props.pop("Position")
        self.conn.emit_signal(
            None, _MPRIS_PATH, "org.freedesktop.DBus.Properties", "PropertiesChanged",
            GLib.Variant("(sa{sv}as)", (_MPRIS_PLAYER, props, [])),
        )


_SNI_PATH = "/StatusNotifierItem"
_MENU_PATH = "/MenuBar"
_SNI_XML = """<node>
  <interface name="org.kde.StatusNotifierItem">
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
  </interface>
</node>"""
_MENU_XML = """<node>
  <interface name="com.canonical.dbusmenu">
    <method name="GetLayout"><arg name="parentId" type="i" direction="in"/><arg name="recursionDepth" type="i" direction="in"/><arg name="propertyNames" type="as" direction="in"/><arg name="revision" type="u" direction="out"/><arg name="layout" type="(ia{sv}av)" direction="out"/></method>
    <method name="GetGroupProperties"><arg name="ids" type="ai" direction="in"/><arg name="propertyNames" type="as" direction="in"/><arg name="properties" type="a(ia{sv})" direction="out"/></method>
    <method name="GetProperty"><arg name="id" type="i" direction="in"/><arg name="name" type="s" direction="in"/><arg name="value" type="v" direction="out"/></method>
    <method name="Event"><arg name="id" type="i" direction="in"/><arg name="eventId" type="s" direction="in"/><arg name="data" type="v" direction="in"/><arg name="timestamp" type="u" direction="in"/></method>
    <method name="EventGroup"><arg name="events" type="a(isvu)" direction="in"/><arg name="idErrors" type="ai" direction="out"/></method>
    <method name="AboutToShow"><arg name="id" type="i" direction="in"/><arg name="updateNeeded" type="b" direction="out"/></method>
    <method name="AboutToShowGroup"><arg name="ids" type="ai" direction="in"/><arg name="updatesNeeded" type="ai" direction="out"/><arg name="idErrors" type="ai" direction="out"/></method>
    <signal name="LayoutUpdated"><arg name="revision" type="u"/><arg name="parent" type="i"/></signal>
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
  </interface>
</node>"""
_MENU_ITEMS = ((1, "Göster"), (2, "Oynat / Duraklat"), (3, "Önceki"), (4, "Sonraki"), (5, "Çıkış"))
_TITLE = "MET Music Player"


class TrayIcon:
    """Üst çubuk simgesi: StatusNotifierItem + mini DBusMenu (saf Gio.DBus).

    İzleyici (GNOME AppIndicator eklentisi) yoksa `registered` False kalır ve
    pencere kapatılınca uygulama normal şekilde çıkar.
    """

    def __init__(self, actions, on_activate):
        self.actions = actions  # {menu_id: callable}
        self.on_activate = on_activate
        self.service = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self.registered = False
        self.conn = None

    def start(self):
        try:
            self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error:
            return
        sni = Gio.DBusNodeInfo.new_for_xml(_SNI_XML)
        menu = Gio.DBusNodeInfo.new_for_xml(_MENU_XML)
        try:
            self.conn.register_object(
                _SNI_PATH, sni.interfaces[0], self._sni_call, self._sni_get, None)
            self.conn.register_object(
                _MENU_PATH, menu.interfaces[0], self._menu_call, self._menu_get, None)
        except GLib.Error:
            return  # aynı süreçte ikinci pencere: simge zaten kayıtlı
        Gio.bus_own_name_on_connection(
            self.conn, self.service, Gio.BusNameOwnerFlags.NONE, None, None)
        if self._register():
            return
        GLib.timeout_add_seconds(20, self._register)

    def _register(self):
        """True döndürürse zamanlayıcı yeniden dener (GLib sözleşmesi tersidir)."""
        try:
            proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None,
                "org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher", None)
            proxy.call_sync(
                "RegisterStatusNotifierItem", GLib.Variant("(s)", (self.service,)),
                Gio.DBusCallFlags.NONE, -1, None)
        except GLib.Error:
            return True
        self.registered = True
        return False

    def _sni_get(self, _c, _s, _p, _i, name):
        return {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "mp3-player"),
            "Title": GLib.Variant("s", _TITLE),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", "mp3-player"),
            "IconPixmap": GLib.Variant("a(iiay)", []),
            "OverlayIconName": GLib.Variant("s", ""),
            "OverlayIconPixmap": GLib.Variant("a(iiay)", []),
            "AttentionIconName": GLib.Variant("s", ""),
            "AttentionIconPixmap": GLib.Variant("a(iiay)", []),
            "AttentionMovieName": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], _TITLE, "")),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", _MENU_PATH),
        }.get(name)

    def _menu_get(self, _c, _s, _p, _i, name):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(name)

    def _sni_call(self, _c, _s, _p, _i, method, _params, inv):
        if method in ("Activate", "SecondaryActivate"):
            self.on_activate()
        inv.return_value(None)

    @staticmethod
    def _props(menu_id, wanted=()):
        if menu_id == 0:
            props = {"children-display": GLib.Variant("s", "submenu")}
        else:
            label = dict(_MENU_ITEMS).get(menu_id, "")
            props = {"label": GLib.Variant("s", label),
                     "enabled": GLib.Variant("b", True),
                     "visible": GLib.Variant("b", True)}
        if wanted:
            props = {k: v for k, v in props.items() if k in wanted}
        return props

    def _node(self, menu_id, wanted=()):
        kids = []
        if menu_id == 0:
            kids = [GLib.Variant("(ia{sv}av)", (i, self._props(i, wanted), []))
                    for i, _ in _MENU_ITEMS]
        return (menu_id, self._props(menu_id, wanted), kids)

    def _menu_call(self, _c, _s, _p, _i, method, params, inv):
        if method == "GetLayout":
            parent, _depth, wanted = params.unpack()
            inv.return_value(GLib.Variant("(u(ia{sv}av))", (1, self._node(parent, tuple(wanted)))))
        elif method == "GetGroupProperties":
            ids, wanted = params.unpack()
            inv.return_value(GLib.Variant(
                "(a(ia{sv}))", ([(i, self._props(i, tuple(wanted))) for i in ids],)))
        elif method == "GetProperty":
            menu_id, name = params.unpack()
            inv.return_value(GLib.Variant(
                "(v)", (self._props(menu_id).get(name, GLib.Variant("s", "")),)))
        elif method == "Event":
            menu_id, event, _data, _ts = params.unpack()
            self._event(menu_id, event)
            inv.return_value(None)
        elif method == "EventGroup":
            for menu_id, event, _data, _ts in params.unpack()[0]:
                self._event(menu_id, event)
            inv.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            inv.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            inv.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            inv.return_error_literal(
                Gio.dbus_error_quark(), Gio.DBusError.UNKNOWN_METHOD, method)

    def _event(self, menu_id, event):
        if event == "clicked" and menu_id in self.actions:
            self.actions[menu_id]()


class Mp3PlayerWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app)
        self.set_title("MET Music Player")
        self.set_icon_name("mp3-player")
        self.set_default_size(720, 540)

        Gst.init(None)
        factory = Gst.ElementFactory.find("playbin3")
        self.player = Gst.ElementFactory.make("playbin3" if factory else "playbin", "player")
        self.player.set_property("volume", 1.0)
        bus = self.player.get_bus()
        bus.add_signal_watch()
        bus.connect("message::eos", self._on_eos)
        bus.connect("message::error", self._on_error)
        bus.connect("message::element", self._on_element)
        self._spectrum = self._setup_spectrum_sink()

        self.playlist = []  # {"path": str, "title": str, "duration": float|None}
        self.current = -1
        self.playing = False
        self.shuffle = False
        self._av_delay = 0.35
        self._spec_gen = 0
        self._tick_n = 0
        self._updating_scale = False
        self._duration_ns = 0

        self._build_ui()
        self._setup_dnd()
        self._load_playlist()
        self._refresh_list()
        self.mpris = MprisService(self)
        self.tray = TrayIcon(
            {1: self.present, 2: self.toggle_play, 3: self.play_prev,
             4: lambda: self.play_next(manual=True), 5: app.quit},
            self.toggle_visible)
        self.tray.start()
        self.connect("close-request", self._on_close_request)
        GLib.timeout_add(500, self._tick)

    def toggle_visible(self):
        if self.is_visible() and self.is_active():
            self.set_visible(False)
        else:
            self.present()

    def _on_close_request(self, _win):
        # Tepsi simgesi varsa çarpı yalnızca gizler; müzik arkada sürer.
        if self.tray.registered:
            self.set_visible(False)
            return True
        return False

    # ---- Arayüz ----
    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(root)

        header = Adw.HeaderBar()
        header.set_title_widget(Gtk.Label(label="MET Music Player"))
        root.append(header)

        btn_folder = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text="Klasör aç")
        btn_folder.connect("clicked", self._on_open_folder)
        header.pack_start(btn_folder)

        btn_files = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="MP3 dosyası ekle")
        btn_files.connect("clicked", self._on_open_files)
        header.pack_start(btn_files)

        self.btn_shuffle = Gtk.ToggleButton(
            icon_name="media-playlist-shuffle-symbolic", tooltip_text="Karışık çal"
        )
        self.btn_shuffle.connect("toggled", self._on_shuffle_toggled)
        header.pack_end(self.btn_shuffle)

        btn_clear = Gtk.Button(icon_name="edit-clear-all-symbolic", tooltip_text="Listeyi temizle")
        btn_clear.connect("clicked", self._on_clear)
        header.pack_end(btn_clear)

        self.empty_label = Gtk.Label(
            label="Başlamak için bir klasörü buraya sürükleyip bırakın\nveya sol üstten Klasör açın",
            justify=Gtk.Justification.CENTER,
        )
        self.empty_label.add_css_class("dim-label")
        self.empty_label.set_vexpand(True)
        self.empty_label.set_valign(Gtk.Align.CENTER)

        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
        # Açıkken tek tıklama seçim yerine etkinleştirmeye gider; kapalıyken
        # tıklama seçer (Ctrl ekler/çıkarır, Shift odakla aralık seçer),
        # çift tıklama row-activated verir.
        self.listbox.set_activate_on_single_click(False)
        self.listbox.connect("row-activated", self._on_row_activated)
        self.listbox.add_css_class("boxed-list")

        self.stack = Gtk.Stack()
        self.stack.set_vexpand(True)
        self.stack.add_named(self.empty_label, "empty")
        scrolled = Gtk.ScrolledWindow()
        self.scrolled = scrolled
        scrolled.set_child(self.listbox)
        scrolled.set_vexpand(True)
        self.stack.add_named(scrolled, "list")
        root.append(self.stack)

        right_click = Gtk.GestureClick.new()
        right_click.set_button(3)
        right_click.connect("pressed", self._on_list_right_click)
        self.listbox.add_controller(right_click)

        key = Gtk.EventControllerKey.new()
        key.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key)

        # Alt kontrol çubuğu
        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        controls.set_margin_top(8)
        controls.set_margin_bottom(8)
        controls.set_margin_start(12)
        controls.set_margin_end(12)
        root.append(controls)

        self.now_label = Gtk.Label(label="Çalan parça yok", ellipsize=3)
        self.now_label.add_css_class("dim-label")
        controls.append(self.now_label)

        seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        controls.append(seek_row)
        self.lbl_pos = Gtk.Label(label="--:--")
        self.lbl_pos.add_css_class("dim-label")
        seek_row.append(self.lbl_pos)
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1000, 1)
        self.scale.set_hexpand(True)
        self.scale.set_draw_value(False)
        self.scale.connect("change-value", self._on_seek)
        seek_row.append(self.scale)
        self.lbl_dur = Gtk.Label(label="--:--")
        self.lbl_dur.add_css_class("dim-label")
        seek_row.append(self.lbl_dur)

        bottom_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        controls.append(bottom_row)

        self.btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.btn_row.set_halign(Gtk.Align.START)
        self.btn_row.set_valign(Gtk.Align.CENTER)
        bottom_row.append(self.btn_row)

        btn_prev = Gtk.Button(icon_name="media-skip-backward-symbolic", tooltip_text="Önceki")
        btn_prev.set_size_request(52, 64)
        btn_prev.connect("clicked", lambda *_: self.play_prev())
        self.btn_row.append(btn_prev)

        self.btn_play = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Oynat / Duraklat")
        self.btn_play.set_size_request(60, 64)
        self.btn_play.add_css_class("suggested-action")
        self.btn_play.connect("clicked", lambda *_: self.toggle_play())
        self.btn_row.append(self.btn_play)

        btn_next = Gtk.Button(icon_name="media-skip-forward-symbolic", tooltip_text="Sonraki")
        btn_next.set_size_request(52, 64)
        btn_next.connect("clicked", lambda *_: self.play_next(manual=True))
        self.btn_row.append(btn_next)

        # Ekolayzer: gerçek spektrum verisi + peak tutucu (yoksa dekoratif mod)
        self.eq_area = Gtk.DrawingArea()
        self.eq_area.set_hexpand(True)
        self.eq_area.set_content_height(64)
        self.eq_area.set_valign(Gtk.Align.CENTER)
        self.eq_area.add_css_class("card")
        self.eq_area.set_draw_func(self._draw_eq, None)
        bottom_row.append(self.eq_area)
        self._eq_levels = []
        self._eq_targets = []
        self._eq_peaks = []
        self._eq_hold = []
        self._eq_last_apply_t = None
        self._last_stream_t = None
        GLib.timeout_add(120, self._eq_tick)

    def _setup_dnd(self):
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

    # ---- Playlist yönetimi ----
    def _collect_mp3s(self, folder):
        found = []
        for root, _dirs, files in os.walk(folder):
            for name in files:
                if name.lower().endswith(".mp3"):
                    found.append(os.path.join(root, name))
        return sorted(found)

    def add_paths(self, gio_files, prepend=False):
        new_files = []
        for gf in gio_files:
            path = gf.get_path()
            if not path:
                continue
            if os.path.isdir(path):
                new_files.extend(self._collect_mp3s(path))
            elif path.lower().endswith(".mp3") and os.path.isfile(path):
                new_files.append(path)
        # Aynı dosya birden geldiyse tekilleştir, sırayı koru
        seen = set()
        new_files = [p for p in new_files if not (p in seen or seen.add(p))]
        if not new_files:
            return
        if prepend:
            # "Birlikte Aç": açılan parçaları listenin en üstüne al ve ilkini çal.
            # Listede zaten olan parça üste taşınır, kopya oluşmaz.
            by_path = {t["path"]: t for t in self.playlist}
            top = []
            for path in new_files:
                track = by_path.get(path)
                if track is None:
                    title, duration = track_info(path)
                    track = {"path": path, "title": title, "duration": duration}
                top.append(track)
            self.playlist = top + [t for t in self.playlist if t["path"] not in seen]
            self._refresh_list()
            self._save_playlist()
            self.play_index(0, autoplay=True)
            return
        existing = {t["path"] for t in self.playlist}
        added = 0
        for path in new_files:
            if path in existing:
                continue
            title, duration = track_info(path)
            self.playlist.append({"path": path, "title": title, "duration": duration})
            existing.add(path)
            added += 1
        self._refresh_list()
        self._save_playlist()
        if added and self.current == -1:
            self.play_index(0, autoplay=False)

    def _refresh_list(self):
        while (row := self.listbox.get_row_at_index(0)) is not None:
            self.listbox.remove(row)
        for i, track in enumerate(self.playlist):
            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            box.set_margin_top(6)
            box.set_margin_bottom(6)
            box.set_margin_start(12)
            box.set_margin_end(12)
            num = Gtk.Label(label=str(i + 1))
            num.add_css_class("dim-label")
            num.set_size_request(30, -1)
            box.append(num)
            name = Gtk.Label(label=track["title"], xalign=0, ellipsize=3)
            name.set_hexpand(True)
            box.append(name)
            dur = Gtk.Label(label=fmt_time(track["duration"]))
            dur.add_css_class("dim-label")
            box.append(dur)
            row.set_child(box)
            self.listbox.append(row)
        self.stack.set_visible_child_name("list" if self.playlist else "empty")
        self._highlight_current()

    def _highlight_current(self):
        # MULTIPLE seçimde select_row tek başına eskisini bırakabilir;
        # vurgu her seferinde yalnızca çalan parçada olsun.
        self.listbox.unselect_all()
        for i in range(len(self.playlist)):
            row = self.listbox.get_row_at_index(i)
            if row is None:
                continue
            if i == self.current:
                self.listbox.select_row(row)
            first = row.get_child()
            if first is not None:
                name_label = first.get_last_child().get_prev_sibling()
                if i == self.current:
                    name_label.add_css_class("accent")
                else:
                    name_label.remove_css_class("accent")

    def _save_playlist(self):
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            PLAYLIST_FILE.write_text(
                json.dumps([t["path"] for t in self.playlist], ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _load_playlist(self):
        try:
            paths = json.loads(PLAYLIST_FILE.read_text(encoding="utf-8"))
        except Exception:
            return
        for path in paths:
            if isinstance(path, str) and path.lower().endswith(".mp3") and os.path.isfile(path):
                title, duration = track_info(path)
                self.playlist.append({"path": path, "title": title, "duration": duration})
        if self.playlist:
            self.current = 0
            self._load_current(play=False)

    # ---- Çalma ----
    def _load_current(self, play=True):
        if not (0 <= self.current < len(self.playlist)):
            return
        self._spec_gen += 1
        uri = Gst.filename_to_uri(self.playlist[self.current]["path"])
        self.player.set_state(Gst.State.NULL)
        self.player.set_property("uri", uri)
        self._duration_ns = 0
        if play:
            self.player.set_state(Gst.State.PLAYING)
            self.playing = True
        else:
            self.playing = False
            self.player.set_state(Gst.State.PAUSED)
        self._update_play_button()
        self._highlight_current()
        self.now_label.set_text(f"♪ {self.playlist[self.current]['title']}")

    def play_index(self, index, autoplay=True):
        if not self.playlist:
            return
        self.current = index % len(self.playlist)
        self._load_current(play=autoplay)

    def toggle_play(self):
        if not self.playlist:
            return
        if self.current == -1:
            self.play_index(0)
            return
        if self.playing:
            self.player.set_state(Gst.State.PAUSED)
            self.playing = False
        else:
            self.player.set_state(Gst.State.PLAYING)
            self.playing = True
        self._update_play_button()

    def play_next(self, manual=False):
        if not self.playlist:
            return
        if self.shuffle and len(self.playlist) > 1:
            choices = [i for i in range(len(self.playlist)) if i != self.current]
            nxt = random.choice(choices)
        else:
            nxt = (self.current + 1) % len(self.playlist)
        self.play_index(nxt, autoplay=True)

    def play_prev(self):
        if not self.playlist:
            return
        pos = self._position_sec()
        if pos is not None and pos > 3:
            self._seek_fraction(0.0)
            return
        self.play_index((self.current - 1) % len(self.playlist), autoplay=True)

    def _update_play_button(self):
        icon = "media-playback-pause-symbolic" if self.playing else "media-playback-start-symbolic"
        self.btn_play.set_icon_name(icon)
        if getattr(self, "mpris", None):
            self.mpris.notify()

    def _on_eos(self, _bus, _msg):
        GLib.idle_add(self.play_next)
        return True

    def _on_error(self, _bus, msg):
        err, _dbg = msg.parse_error()
        print(f"Oynatma hatası: {err}", file=sys.stderr)
        GLib.idle_add(self.play_next)
        return True

    def _setup_spectrum_sink(self):
        """Ses zincirine spectrum öğesi ekler; olmazsa None (dekoratif moda düşülür)."""
        try:
            reg = Gst.Registry.get()
            if reg.find_feature("spectrum", Gst.ElementFactory) is None:
                return None
            if reg.find_feature("audioconvert", Gst.ElementFactory) is None:
                return None
            sink = Gst.parse_bin_from_description(
                "audioconvert ! spectrum name=eq_sp bands=2048 "
                "threshold=-57 interval=16666667 post-messages=true "
                "! audioconvert ! autoaudiosink",
                True,
            )
            if sink.get_by_name("eq_sp") is None:
                return None
            self.player.set_property("audio-sink", sink)
            return sink.get_by_name("eq_sp")
        except Exception as err:
            print(f"Gerçek spektrum kurulamadı, dekoratif animasyon kullanılacak: {err}")
            return None

    def _on_element(self, _bus, msg):
        if self._spectrum is None:
            return True
        st = msg.get_structure()
        if st is None or st.get_name() != "spectrum":
            return True
        try:
            mags = list(st.get_value("magnitude"))
        except Exception:
            return True
        if not mags:
            return True
        bars = log_rebin(mags)
        if st.has_field("stream-time"):
            try:
                self._last_stream_t = int(st.get_value("stream-time"))
            except (TypeError, ValueError):
                pass
        GLib.timeout_add(int(self._av_delay * 1000), self._apply_spec_frame,
                         (bars, self._spec_gen))
        return True

    def _apply_spec_frame(self, payload):
        """Gecikmiş spektrum karesini uygular; bayat/duraklatılmış kareyi düşürür."""
        bars, gen = payload
        if gen != self._spec_gen or not self.playing or self._spectrum is None:
            return False
        n = len(bars)
        if len(self._eq_levels) != n:
            self._eq_levels = [0.0] * n
            self._eq_peaks = [0.0] * n
            self._eq_hold = [0.0] * n
        now = time.monotonic()
        dt = min(0.1, max(0.0, now - (self._eq_last_apply_t or now)))
        self._eq_last_apply_t = now
        for i, db in enumerate(bars):
            lv = spec_level(db, i, n)
            self._eq_levels[i] = lv
            pk, hd = peak_step(self._eq_peaks[i], self._eq_hold[i], lv, now, dt)
            self._eq_peaks[i], self._eq_hold[i] = pk, hd
        self.eq_area.queue_draw()
        return False

    def _refresh_av_delay(self):
        """Analiz-işitme önceliğini konum farkından ölçüp yumuşatır."""
        if self._last_stream_t is None:
            return
        ok, pos = self.player.query_position(Gst.Format.TIME)
        if not ok:
            return
        sample = max(0.0, min(1.5, (self._last_stream_t - pos) / Gst.SECOND))
        self._av_delay += 0.3 * (sample - self._av_delay)

    # ---- Süre çubuğu / ses ----
    def _position_sec(self):
        ok, pos = self.player.query_position(Gst.Format.TIME)
        return pos / Gst.SECOND if ok else None

    def _seek_fraction(self, frac):
        ok, dur = self.player.query_duration(Gst.Format.TIME)
        if not ok or dur <= 0:
            return
        ns = int(dur * max(0.0, min(1.0, frac)))
        self.player.seek_simple(
            Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT, ns
        )
        self._spec_gen += 1

    def _on_seek(self, _scale, _scroll, value):
        if self._updating_scale:
            return False
        self._seek_fraction(value / 1000.0)
        return False

    def _tick(self):
        ok_d, dur = self.player.query_duration(Gst.Format.TIME)
        ok_p, pos = self.player.query_position(Gst.Format.TIME)
        if ok_d and dur > 0:
            self._duration_ns = dur
            self.lbl_dur.set_text(fmt_time(dur / Gst.SECOND))
            if ok_p:
                self._updating_scale = True
                self.scale.set_value(pos / dur * 1000.0)
                self._updating_scale = False
                self.lbl_pos.set_text(fmt_time(pos / Gst.SECOND))
        else:
            track = self.playlist[self.current] if 0 <= self.current < len(self.playlist) else None
            if track and track["duration"]:
                self.lbl_dur.set_text(fmt_time(track["duration"]))
        self._tick_n += 1
        if self.playing and self._tick_n % 4 == 0:
            self._refresh_av_delay()
        return True

    # ---- Ekolayzer animasyonu ----
    def _eq_tick(self):
        if self._spectrum is None:
            self._eq_fake()
            return True
        # Gerçek veri spectrum mesajlarıyla gelir; duraklayınca çubukları söndür
        n = len(self._eq_levels)
        if len(self._eq_peaks) != n:
            self._eq_peaks = [0.0] * n
        if not self.playing and any(v > 0.003 for v in self._eq_levels + self._eq_peaks):
            self._eq_levels = [max(0.0, lv - 0.08) for lv in self._eq_levels]
            self._eq_peaks = [max(lv, pk - 0.08)
                              for lv, pk in zip(self._eq_levels, self._eq_peaks)]
            self.eq_area.queue_draw()
        return True

    def _eq_fake(self):
        """Gerçek spektrum kurulamazsa kullanılan dekoratif animasyon."""
        n = 28
        if len(self._eq_levels) != n:
            self._eq_levels = [0.0] * n
            self._eq_targets = [0.0] * n
            self._eq_peaks = [0.0] * n
            self._eq_hold = [0.0] * n
        changed = False
        for i in range(n):
            if self.playing and random.random() < 0.35:
                self._eq_targets[i] = random.random()
            elif not self.playing:
                self._eq_targets[i] = 0.0
            lv = self._eq_levels[i] + (self._eq_targets[i] - self._eq_levels[i]) * 0.45
            if abs(lv - self._eq_levels[i]) > 0.002:
                changed = True
            self._eq_levels[i] = lv
        self._eq_peaks = list(self._eq_levels)
        if changed or self.playing:
            self.eq_area.queue_draw()

    def _draw_eq(self, _area, cr, width, height, _data):
        n = len(self._eq_levels) or 1
        gap, bar_w = 6, 7
        total = n * (bar_w + gap) - gap
        x0 = max(8, (width - total) / 2)
        base = height - 8
        span = max(1, base - 16)
        if self.playing:
            bar_rgb = (0x1C / 255, 0x71 / 255, 0xD8 / 255)
            peak_rgb = (0x77 / 255, 0xAA / 255, 0xE8 / 255)
        else:
            bar_rgb = (0.6, 0.6, 0.6)
            peak_rgb = (0.8, 0.8, 0.8)
        cr.set_source_rgb(*bar_rgb)
        for i, lv in enumerate(self._eq_levels):
            h = 4 + lv * span
            cr.rectangle(x0 + i * (bar_w + gap), base - h, bar_w, h)
        cr.fill()
        peaks = self._eq_peaks if len(self._eq_peaks) == n else [0.0] * n
        cr.set_source_rgb(*peak_rgb)
        for i, pk in enumerate(peaks):
            y = base - pk * span
            cr.rectangle(x0 + i * (bar_w + gap), y - 1, bar_w, 2)
        cr.fill()

    # ---- Olaylar ----
    def _on_drop(self, _target, value, _x, _y):
        try:
            files = value.get_files()
        except Exception:
            return False
        if not files:
            return False
        self.add_paths(files)
        return True

    def _on_row_activated(self, _listbox, row):
        self.play_index(row.get_index(), autoplay=True)

    def _on_key_pressed(self, _ctl, keyval, _keycode, _state):
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace):
            rows = self.listbox.get_selected_rows()
            if rows:
                self._remove_indices([r.get_index() for r in rows])
                return True
        return False

    def _on_list_right_click(self, _gesture, _n_press, _x, _y):
        row = self.listbox.get_row_at_y(_y)
        if row is None:
            return
        index = row.get_index()
        # Sağ tıklanan satır seçimde değilse dosyadaki gibi onu tek seçili yap;
        # seçimdeyse çoklu seçim korunur.
        if row not in self.listbox.get_selected_rows():
            self.listbox.unselect_all()
            self.listbox.select_row(row)
        selected = sorted(r.get_index() for r in self.listbox.get_selected_rows())

        popover = Gtk.Popover()
        popover.set_parent(row)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        popover.set_child(box)
        popover.connect("closed", lambda *_a: popover.unparent())

        def keep_this(_btn):
            popover.popdown()
            popover.unparent()
            self._keep_only([index])

        def keep_selected(_btn):
            popover.popdown()
            popover.unparent()
            self._keep_only(selected)

        def remove_selected(_btn):
            popover.popdown()
            popover.unparent()
            self._remove_indices(selected)

        btn_this = Gtk.Button(label="Sadece bunu bırak")
        btn_this.connect("clicked", keep_this)
        box.append(btn_this)
        btn_remove = Gtk.Button(label="Kaldır")
        btn_remove.connect("clicked", remove_selected)
        box.append(btn_remove)
        if len(selected) > 1:
            btn_selected = Gtk.Button(label="Sadece seçilileri bırak")
            btn_selected.connect("clicked", keep_selected)
            box.append(btn_selected)
        self._context_popover = popover
        popover.popup()

    def _keep_only(self, indices):
        keep = sorted({i for i in indices if 0 <= i < len(self.playlist)})
        if not keep or len(keep) == len(self.playlist):
            return
        current_kept = self.current in keep
        self.playlist = [self.playlist[i] for i in keep]
        if current_kept:
            # Çalan parça kaldıysa akışı bölmeden yalnızca sırası değişir.
            self.current = keep.index(self.current)
            self._refresh_list()
        else:
            # Kalan parça kendiliğinden başlamasın; yüklensin, duraklasın.
            self.current = 0
            self._refresh_list()
            self._load_current(play=False)
        self._save_playlist()

    def _remove_indices(self, indices):
        remove = {i for i in indices if 0 <= i < len(self.playlist)}
        if not remove:
            return
        if len(remove) == len(self.playlist):
            self.player.set_state(Gst.State.NULL)
            self.playlist.clear()
            self.current = -1
            self.playing = False
            self.now_label.set_text("Çalan parça yok")
            self._update_play_button()
            self._refresh_list()
            self._save_playlist()
            return
        was_current = self.current in remove
        old_current = self.current
        # Liste yenilenirken kaydırma en üste atlamasın diye konumu sakla.
        vadj = self.scrolled.get_vadjustment()
        scroll_value = vadj.get_value()
        self.playlist = [t for i, t in enumerate(self.playlist) if i not in remove]
        if was_current:
            before = sum(1 for i in range(old_current) if i not in remove)
            self.current = min(before, len(self.playlist) - 1)
        elif old_current != -1:
            self.current = old_current - sum(1 for i in remove if i < old_current)
        self._refresh_list()
        self._save_playlist()
        if was_current:
            self._load_current(play=True)

        def restore_scroll():
            vadj.set_value(scroll_value)
            return GLib.SOURCE_REMOVE

        vadj.set_value(scroll_value)
        GLib.idle_add(restore_scroll)

    def _remove_index(self, index):
        self._remove_indices([index])

    def _on_open_folder(self, _btn):
        dlg = Gtk.FileDialog.new()
        dlg.set_title("Müzik klasörü seç")
        dlg.select_folder(self, None, self._on_folder_done)

    def _on_folder_done(self, dlg, result):
        try:
            folder = dlg.select_folder_finish(result)
        except Exception:
            return
        if folder is not None:
            self.add_paths([folder])

    def _on_open_files(self, _btn):
        dlg = Gtk.FileDialog.new()
        dlg.set_title("MP3 dosyaları seç")
        f = Gtk.FileFilter()
        f.set_name("MP3 ses dosyaları")
        f.add_pattern("*.mp3")
        f.add_mime_type("audio/mpeg")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        dlg.set_filters(filters)
        dlg.open_multiple(self, None, self._on_files_done)

    def _on_files_done(self, dlg, result):
        try:
            model = dlg.open_multiple_finish(result)
        except Exception:
            return
        if model is None:
            return
        self.add_paths([model.get_item(i) for i in range(model.get_n_items())])

    def _on_shuffle_toggled(self, btn):
        self.shuffle = btn.get_active()

    def _on_clear(self, _btn):
        self.player.set_state(Gst.State.NULL)
        self.playlist.clear()
        self.current = -1
        self.playing = False
        self.now_label.set_text("Çalan parça yok")
        self._update_play_button()
        self._refresh_list()
        self._save_playlist()


class Mp3PlayerApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)

    def _window(self):
        win = self.props.active_window
        if not win:
            win = Mp3PlayerWindow(self)
            self.hold()  # pencere gizliyken de süreç yaşasın; çıkış app.quit()
        return win

    def do_activate(self):
        self._window().present()

    def do_open(self, files, *_args):
        win = self._window()
        win.add_paths(files, prepend=True)
        win.present()


def main():
    app = Mp3PlayerApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
