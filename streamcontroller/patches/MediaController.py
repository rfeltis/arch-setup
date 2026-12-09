from functools import lru_cache
from itertools import groupby
import hashlib
import threading
import dbus
import sys
import os
import io
import base64
import globals as gl

from urllib.parse import urlparse
import requests

from loguru import logger as log

class MediaController:
    def __init__(self):
        self.session_bus = dbus.SessionBus()
        self._lock = threading.RLock()
        self.mpris_players = []
        self._mpris_entries = []
        self.last_active_bus_name = None
        self._prev_playing_bus_names = set()

        self.update_players()

    def update_players(self):
        mpris_entries = []
        try:
            bus_names = [
                str(name)
                for name in self.session_bus.list_names()
                if str(name).startswith("org.mpris.MediaPlayer2.")
                and str(name) != "org.mpris.MediaPlayer2.playerctld"
            ]
            # Prefer plasma-browser-integration over native browser MPRIS (it exposes artUrl & clean titles)
            bus_names.sort(
                key=lambda n: (n != "org.mpris.MediaPlayer2.plasma-browser-integration", n)
            )
            for name in bus_names:
                try:
                    proxy = self.session_bus.get_object(name, '/org/mpris/MediaPlayer2')
                    mpris_entries.append((name, proxy))
                except dbus.exceptions.DBusException as e:
                    if e.get_dbus_name() != "com.github.altdesktop.playerctld.NoActivePlayer":
                        log.warning(e)
        except Exception as e:
            log.error("Could not connect to D-Bus session bus. Is the D-Bus daemon running?", e)
            return
        self._mpris_entries = mpris_entries
        self.mpris_players = [proxy for _, proxy in mpris_entries]

    def _get_player_identity(self, proxy) -> str | None:
        try:
            properties = dbus.Interface(proxy, 'org.freedesktop.DBus.Properties')
            return str(properties.Get('org.mpris.MediaPlayer2', 'Identity'))
        except dbus.exceptions.DBusException as e:
            if e.get_dbus_name() != "com.github.altdesktop.playerctld.NoActivePlayer":
                log.warning(e)
            return None

    def _get_player_status(self, proxy) -> str | None:
        try:
            properties = dbus.Interface(proxy, 'org.freedesktop.DBus.Properties')
            return str(properties.Get('org.mpris.MediaPlayer2.Player', 'PlaybackStatus'))
        except dbus.exceptions.DBusException as e:
            if e.get_dbus_name() != "com.github.altdesktop.playerctld.NoActivePlayer":
                log.warning(e)
            return None

    def _dedupe_entries(self, entries):
        """Prefer plasma-browser-integration over native browser MPRIS when both share an Identity."""
        pbi_identities = set()
        for name, proxy in entries:
            if name == "org.mpris.MediaPlayer2.plasma-browser-integration":
                ident = self._get_player_identity(proxy)
                if ident:
                    pbi_identities.add(ident)

        result = []
        for name, proxy in entries:
            if name != "org.mpris.MediaPlayer2.plasma-browser-integration":
                ident = self._get_player_identity(proxy)
                if ident and ident in pbi_identities:
                    continue
            result.append((name, proxy))
        return result

    def _get_active_entry(self):
        """Return (bus_name, proxy) for the currently playing player, or the last active player."""
        with self._lock:
            self.update_players()
            entries = self._dedupe_entries(self._mpris_entries)
            if not entries:
                self._prev_playing_bus_names = set()
                return None

            playing = []
            paused = []
            for name, proxy in entries:
                st = self._get_player_status(proxy)
                if st == "Playing":
                    playing.append((name, proxy))
                elif st == "Paused":
                    paused.append((name, proxy))

            if playing:
                playing_names = {name for name, _ in playing}
                newly_playing = [
                    name for name, _ in playing if name not in self._prev_playing_bus_names
                ]
                if newly_playing:
                    self.last_active_bus_name = newly_playing[0]
                elif self.last_active_bus_name not in playing_names:
                    self.last_active_bus_name = playing[0][0]
                self._prev_playing_bus_names = playing_names

                for name, proxy in playing:
                    if name == self.last_active_bus_name:
                        return (name, proxy)
                return playing[0]

            # Nothing is currently playing; resume/show the last active player if still running
            self._prev_playing_bus_names = set()
            if self.last_active_bus_name:
                for name, proxy in entries:
                    if name == self.last_active_bus_name:
                        return (name, proxy)

            chosen = paused[0] if paused else entries[0]
            self.last_active_bus_name = chosen[0]
            return chosen

    def _get_target_entries(self, player_name: str = None):
        with self._lock:
            if player_name in [None, ""]:
                active = self._get_active_entry()
                return [active] if active is not None else []

            self.update_players()
            entries = self._dedupe_entries(self._mpris_entries)
            matched = []
            for name, proxy in entries:
                if self._get_player_identity(proxy) == player_name:
                    matched.append((name, proxy))
            return matched

    def get_player_names(self, remove_duplicates = False):
        names = []
        try:
            self.update_players()
            for player in self.mpris_players:
                properties = dbus.Interface(player, 'org.freedesktop.DBus.Properties')
                name = properties.Get('org.mpris.MediaPlayer2', 'Identity')
                if remove_duplicates:
                    if name in names:
                        continue
                names.append(str(name))
        except Exception as e:
            log.error("Could not connect to D-Bus session bus. Is the D-Bus daemon running?", e)
        return names
    
    def get_matching_ifaces(self, player_name: str = None) -> list[dbus.Interface]:
        """
        Retrieves a list of dbus interfaces that match the given player name.

        Args:
            player_name (str, optional): The name of the player to match. Defaults to None.
            If not provided, the currently active (playing or last-active) player interface is returned.

        Returns:
            list[dbus.Interface]: A list of dbus interfaces that match the given player name.
        """
        ifaces = []
        for _, player in self._get_target_entries(player_name):
            try:
                iface = dbus.Interface(player, 'org.mpris.MediaPlayer2.Player')
                ifaces.append(iface)
            except dbus.exceptions.DBusException as e:
                if e.get_dbus_name() != "com.github.altdesktop.playerctld.NoActivePlayer":
                    log.warning(e)
        return ifaces
    
    def pause(self, player_name: str = None):
        """
        Pauses the media player specified by the `player_name` parameter.

        Args:
            player_name (str, optional): The name of the media player to pause.
            If not provided, all currently playing media players will be paused
            (while remembering the active player for resume).

        Returns:
            None
        """
        status = []
        if player_name in [None, ""]:
            with self._lock:
                active = self._get_active_entry()
                playing_entries = [
                    (name, proxy)
                    for name, proxy in self._dedupe_entries(self._mpris_entries)
                    if self._get_player_status(proxy) == "Playing"
                ]
                targets = playing_entries if playing_entries else ([active] if active else [])
            for _, proxy in targets:
                try:
                    iface = dbus.Interface(proxy, 'org.mpris.MediaPlayer2.Player')
                    iface.Pause()
                    status.append(True)
                except dbus.exceptions.DBusException as e:
                    log.error(e)
                    status.append(False)
            return self.compress_list(status)

        ifaces = self.get_matching_ifaces(player_name)
        for iface in ifaces:
            try:
                iface.Pause()
                status.append(True)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                status.append(False)
        return self.compress_list(status)

    def play(self, player_name: str = None):
        """
        Plays the media player specified by the `player_name` parameter.

        Args:
            player_name (str, optional): The name of the media player to play.
            If not provided, only the active/last-active media player will be played.

        Returns:
            None
        """
        status = []
        ifaces = self.get_matching_ifaces(player_name)
        for iface in ifaces:
            try:
                iface.Play()
                status.append(True)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                status.append(False)
        return self.compress_list(status)
        
    def toggle(self, player_name: str = None):
        """
        Toggles the playback state of the media player specified by the `player_name` parameter.

        Args:
            player_name (str, optional): The name of the media player to toggle.
            If not provided, pauses any playing player(s) or resumes the last active player.

        Returns:
            None
        """
        if player_name in [None, ""]:
            cur_status = self.status(None)
            if cur_status and cur_status[0] == "Playing":
                return self.pause(None)
            return self.play(None)

        status = []
        ifaces = self.get_matching_ifaces(player_name)
        for iface in ifaces:
            try:
                iface.PlayPause()
                status.append(True)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                status.append(False)
        return self.compress_list(status)
        
    def stop(self, player_name: str = None):
        """
        Stops the media player specified by the `player_name` parameter.

        Args:
            player_name (str, optional): The name of the media player to stop.
            If not provided, all media players will be stopped.

        Returns:
            None
        """
        status = []
        ifaces = self.get_matching_ifaces(player_name)
        for iface in ifaces:
            try:
                iface.Stop()
                status.append(True)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                status.append(False)
        return self.compress_list(status)

    def next(self, player_name: str = None):
        """
        Plays the next track for the media player specified by the `player_name` parameter.
        If `player_name` is not provided, it will play the next track for all media players.

        Args:
            player_name (str, optional): The name of the media player. Defaults to None.

        Returns:
            None
        """
        status = []
        ifaces = self.get_matching_ifaces(player_name)
        for iface in ifaces:
            try:
                iface.Next()
                status.append(True)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                status.append(False)

        return self.compress_list(status)

    def previous(self, player_name: str = None):
        """
        Plays the previous track for the media player specified by the `player_name` parameter.
        If `player_name` is not provided, it will play the previous track for all media players.

        Args:
            player_name (str, optional): The name of the media player. Defaults to None.

        Returns:
            None
        """
        status = []
        ifaces = self.get_matching_ifaces(player_name)
        for iface in ifaces:
            try:
                iface.Previous()
                status.append(True)
            except (KeyError, IndexError) as e:
                status.append(False)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                status.append(False)

        return self.compress_list(status)

    def status(self, player_name: str = None) -> list[bool]:
        ifaces = self.get_matching_ifaces(player_name)
        status = []
        for iface in ifaces:
            try:
                properties = dbus.Interface(iface, 'org.freedesktop.DBus.Properties')
                status.append(str(properties.Get('org.mpris.MediaPlayer2.Player', 'PlaybackStatus')))
            except (KeyError, IndexError) as e:
                status.append(None)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                status.append(None)

        return self.compress_list(status)
    
    def title(self, player_name: str = None) -> list[str]:
        ifaces = self.get_matching_ifaces(player_name)
        titles = []
        for iface in ifaces:
            try:
                properties = dbus.Interface(iface, 'org.freedesktop.DBus.Properties')
                metadata = properties.Get('org.mpris.MediaPlayer2.Player', 'Metadata')
                titles.append(str(metadata['xesam:title']))
            except (KeyError, IndexError) as e:
                titles.append(None)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                titles.append(None)

        return self.compress_list(titles)
    
    def artist(self, player_name: str = None) -> list[str]:
        ifaces = self.get_matching_ifaces(player_name)
        titles = []
        for iface in ifaces:
            try:
                properties = dbus.Interface(iface, 'org.freedesktop.DBus.Properties')
                metadata = properties.Get('org.mpris.MediaPlayer2.Player', 'Metadata')
                artist_val = metadata['xesam:artist']
                if isinstance(artist_val, (list, tuple, dbus.Array)) and len(artist_val) > 0:
                    titles.append(str(artist_val[0]))
                elif isinstance(artist_val, str):
                    titles.append(str(artist_val))
                else:
                    titles.append(None)
            except (KeyError, IndexError) as e:
                titles.append(None)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                titles.append(None)

        return self.compress_list(titles)

    def duration(self, player_name: str = None) -> list[float]:
        ifaces = self.get_matching_ifaces(player_name)
        durations = []
        for iface in ifaces:
            try:
                properties = dbus.Interface(iface, 'org.freedesktop.DBus.Properties')
                metadata = properties.Get('org.mpris.MediaPlayer2.Player', 'Metadata')
                if 'mpris:length' in metadata:
                    durations.append(float(metadata['mpris:length']) / 1000000.0)
                else:
                    durations.append(0.0)
            except Exception as e:
                durations.append(0.0)

        return self.compress_list(durations)

    def position(self, player_name: str = None) -> list[float]:
        ifaces = self.get_matching_ifaces(player_name)
        positions = []
        for iface in ifaces:
            try:
                properties = dbus.Interface(iface, 'org.freedesktop.DBus.Properties')
                pos_us = properties.Get('org.mpris.MediaPlayer2.Player', 'Position')
                positions.append(float(pos_us) / 1000000.0)
            except Exception as e:
                positions.append(0.0)

        return self.compress_list(positions)

    def player_key(self, player_name: str = None) -> list[str]:
        keys = []
        for bus_name, player in self._get_target_entries(player_name):
            try:
                properties = dbus.Interface(player, 'org.freedesktop.DBus.Properties')
                identity = str(properties.Get('org.mpris.MediaPlayer2', 'Identity')).lower()
                desktop_entry = ""
                try:
                    desktop_entry = str(properties.Get('org.mpris.MediaPlayer2', 'DesktopEntry')).lower()
                except Exception:
                    pass

                combined = f"{identity} {desktop_entry} {str(bus_name)}".lower()
                if "spotify" in combined:
                    keys.append("spotify")
                elif "chrome" in combined or "chromium" in combined:
                    keys.append("chrome")
                elif "firefox" in combined:
                    keys.append("firefox")
                elif "vlc" in combined:
                    keys.append("vlc")
                elif "rhythmbox" in combined:
                    keys.append("rhythmbox")
                elif desktop_entry:
                    keys.append(desktop_entry)
                else:
                    keys.append(identity)
            except Exception as e:
                keys.append(None)

        return self.compress_list(keys)
    
    def thumbnail(self, player_name: str = None) -> list[str]:
        ifaces = self.get_matching_ifaces(player_name)
        thumbnails = []
        for iface in ifaces:
            try:
                properties = dbus.Interface(iface, 'org.freedesktop.DBus.Properties')
                metadata = properties.Get('org.mpris.MediaPlayer2.Player', 'Metadata')
                raw_path = metadata.get('mpris:artUrl')
                if not raw_path:
                    thumbnails.append(None)
                    continue
                path = str(raw_path)
                if path in ["", "None"]:
                    thumbnails.append(None)
                    continue
                if path.startswith("data:"):
                    header, data = path.split(',', 1)
                    encoding = header.split(';')[1]
                    if encoding == "base64":
                        thumb = io.BytesIO(base64.b64decode(data))
                        thumbnails.append(thumb)
                        continue
                if path.startswith("http://") or path.startswith("https://"):
                    path = self.get_web_thumnail(path)
                if not path:
                    thumbnails.append(None)
                    continue
                path = path.replace("file://", "")
                thumbnails.append(path)
            except (KeyError, IndexError) as e:
                thumbnails.append(None)
            except dbus.exceptions.DBusException as e:
                log.error(e)
                thumbnails.append(None)            

        if all(t is None for t in thumbnails):
            return None
        return self.compress_list(thumbnails)

    def compress_list(self, _list) -> list | bool:
        if len(_list) == 0:
            return None
        
        def all_equal(iterable):
            if len(set(iterable)) == 0:
                return True
            
            first_element = iterable[0]
            first_element_occurrences = 0
            for element in iterable:
                if element == first_element:
                    first_element_occurrences += 1

            return first_element_occurrences == len(iterable)
        
        
        if all_equal(_list):
            return [_list[0]]
        
        return _list
    
    @lru_cache
    def get_web_thumnail(self, url: str) -> str:
        path = os.path.join(gl.DATA_PATH, "com_core447_MediaPlugin", "cache")
        # Download image
        return self.download_file(url, path)

    def get_file_name_from_url(self, url: str):
        """
        Generates a unique filename for a URL so query-param artwork URLs don't collide.
        """
        return hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]

    def download_file(self, url: str, path: str = "", file_name: str = None) -> str:
        """
        Downloads a file from the specified URL and saves it to the specified path.

        Args:
            url (str): The URL of the file to be downloaded.
            path (str): The path of the directory where the file will be saved. If a directory is provided, the filename will be extracted from the URL and appended to the path.

        Returns:
            path (str): The path of the downloaded file.
        """

        try:
            response = requests.get(url, stream=True)
        except requests.exceptions.RequestException as e:
            log.error(f"An error occurred during the request: {e}")
            return None

        if file_name is None:
            file_name = self.get_file_name_from_url(url)

        file_name = os.path.splitext(file_name)[0]
        _, extension = response.headers["content-type"].split("/")
        file_name += f".{extension}"

        path = os.path.join(path, file_name)

        if os.path.dirname(path) != "":
            os.makedirs(os.path.dirname(path), exist_ok=True)

        with open(path, "wb") as f:
            f.write(response.content)

        return path
