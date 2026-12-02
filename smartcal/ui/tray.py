"""System tray icon: left-click toggles the agenda popup, right-click opens a menu."""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date, datetime

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QActionGroup, QDesktopServices, QIcon
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .. import agenda, google_auth, sounds, updates
from ..textutil import plain_line
from . import appicon, meeting_menus, motion

log = logging.getLogger(__name__)

STOP_WAIT_MS = 3000
ADD_TEXT = "Add Google account…"
CANCEL_TEXT = "Cancel Google sign-in"
ACCOUNTS_TEXT = "Accounts"
NO_ACCOUNTS_TEXT = "No accounts"
RESTORE_TEXT = "Restore hidden"
NOTHING_HIDDEN_TEXT = "Nothing hidden"
RESTORE_ALL_TEXT = "Restore all hidden"
RESTORE_TITLE_MAX = 40
ANIMATIONS_TEXT = "Animations"
CHECK_UPDATES_TEXT = "Check for updates daily"
SOUNDS_TEXT = "Play sounds"
TEST_TOAST_TEXT = "Send test notification"
ANIMATION_CHOICES = (("on", "On"), ("auto", "Follow Windows"), ("off", "Off"))


def menu_text(text: str) -> str:
    """Plain text for a QAction label: control/bidi/zero-width characters removed,
    whitespace collapsed (textutil.plain_line), and `&` doubled so Qt never reads it
    as a mnemonic."""
    return plain_line(text).replace("&", "&&")


def restore_label(info: dict) -> str:
    """'Title (series)' or 'Title (Nov 4)', the title shortened to RESTORE_TITLE_MAX."""
    title = plain_line(str(info.get("title") or "")) or "(no title)"
    if len(title) > RESTORE_TITLE_MAX:
        title = title[:RESTORE_TITLE_MAX - 1].rstrip() + "…"
    if info.get("scope") == "series":
        suffix = "series"
    else:
        try:
            d = date.fromisoformat(str(info.get("when")))
            suffix = f"{d:%b} {d.day}"
        except ValueError:
            suffix = "this meeting"
    return menu_text(f"{title} ({suffix})")


def dialog_visible(dlg) -> bool:
    """True if `dlg` is a live, visible widget (False for None or a deleted wrapper)."""
    if dlg is None:
        return False
    try:
        return bool(dlg.isVisible())
    except RuntimeError:  # underlying C++ object already deleted
        return False


def track_dialog(holder: list, dlg) -> None:
    """Remember `dlg` in `holder` (a 1-item list) until it is destroyed. A late
    `destroyed` from an older dialog never clears a newer one."""
    holder[:] = [dlg]

    def forget(*_args, d=dlg) -> None:
        if holder and holder[0] is d:
            holder.clear()
    dlg.destroyed.connect(forget)


def make_icon(day: int) -> QIcon:
    """v0.12.2: the app icon (appicon.ICON_VARIANT) for today, one pixmap per tray /
    window size, drawn in the UI's colors. Never raises (falls back to the old icon)."""
    return appicon.build_icon(day=day)


def apply_icon(tray, day: int) -> None:
    """The tray icon and every window's icon (taskbar button, dialogs) for `day`."""
    icon = make_icon(day)
    tray.setIcon(icon)
    try:
        QApplication.setWindowIcon(icon)
    except Exception:  # noqa: BLE001
        log.exception("setting the window icon failed")


class TrayController(QSystemTrayIcon):
    _add_done = pyqtSignal(int, str, str)   # generation, status, message
    signin_changed = pyqtSignal(bool)       # a Google sign-in started (True) / ended
    _update_found = pyqtSignal(str)         # a newer release exists (from a worker thread)

    def __init__(self, popup, worker, cache, settings, parent=None,
                 on_accounts_changed=None, add_account_fn=None, on_open_settings=None, reminders=None,
                 on_before_exit=None, exit_fn=os._exit, cancel_signin_fn=None,
                 clock=time.monotonic, instance=None, accounts_fn=None,
                 on_visibility_changed=None, update_check_fn=None, send_test_fn=None):
        super().__init__(parent)
        self.popup, self.worker = popup, worker
        self._instance = instance   # SingleInstance: released first thing on Quit
        self._on_before_exit = on_before_exit
        self._exit = exit_fn
        self._quit_app = QApplication.quit
        self.cache, self.settings = cache, settings
        self._on_accounts_changed = on_accounts_changed
        self._add_account_fn = add_account_fn or google_auth.add_account
        self._cancel_signin_fn = cancel_signin_fn or google_auth.SIGN_IN.cancel
        self._clock = clock
        self._add_started = 0.0
        self._add_gen = 0
        self._on_open_settings = on_open_settings
        self._accounts_fn = accounts_fn or google_auth.list_accounts
        # Called after the tray menu changed what is shown (an account shown/hidden, a
        # meeting restored): run.py refreshes the window, toasts and Settings.
        self._on_visibility_changed = on_visibility_changed
        self.reminders = reminders
        self._reminders_ref: list = []
        self._adding = False
        self._attention = False
        self._icon_day = 0
        self.now = lambda: datetime.now().astimezone()   # injectable for tests
        apply_icon(self, datetime.now().day)
        menu = QMenu()
        self._add_action = QAction(ADD_TEXT, menu)
        self._add_action.triggered.connect(lambda _checked=False: self._on_add_triggered())
        self._sync_action = QAction("Sync now", menu)
        self._sync_action.triggered.connect(lambda _checked=False: self.worker.sync_now())
        self._settings_action = QAction("Settings…", menu)
        self._settings_action.triggered.connect(lambda _checked=False: self.open_settings())
        self._reminders_action = QAction("Reminders…", menu)
        self._reminders_action.triggered.connect(lambda _checked=False: self.open_reminders())
        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(lambda _checked=False: self.quit())
        # Built when the tray menu is about to show, so they are always current.
        self.accounts_menu = QMenu(ACCOUNTS_TEXT, menu)
        self.restore_menu = QMenu(RESTORE_TEXT, menu)
        self.restore_menu.aboutToShow.connect(self._build_restore_menu)
        # Animations ▸ On / Follow Windows / Off (radio marks, one click).
        self.animations_menu = QMenu(ANIMATIONS_TEXT, menu)
        self._animations_group = QActionGroup(self.animations_menu)
        self._animations_group.setExclusive(True)
        for mode, name in ANIMATION_CHOICES:
            act = QAction(name, self.animations_menu)
            act.setCheckable(True)
            act.setData(mode)
            act.triggered.connect(lambda _c=False, m=mode: self.set_animations(m))
            self._animations_group.addAction(act)
            self.animations_menu.addAction(act)
        # v0.13.0: "Update available" (visible only when a newer release exists) and the
        # switch for the daily check.
        self._update_action = QAction("", menu)
        self._update_action.setVisible(False)
        self._update_action.triggered.connect(
            lambda _checked=False: QDesktopServices.openUrl(QUrl(updates.RELEASES_URL)))
        self._check_updates_action = QAction(CHECK_UPDATES_TEXT, menu)
        self._check_updates_action.setCheckable(True)
        self._check_updates_action.setChecked(getattr(settings, "check_updates", True))
        self._check_updates_action.triggered.connect(self.set_check_updates)
        self._update_check_fn = update_check_fn
        # v0.14.0: "Play sounds" switch and "Send test notification".
        self._sounds_action = QAction(SOUNDS_TEXT, menu)
        self._sounds_action.setCheckable(True)
        self._sounds_action.setChecked(getattr(settings, "sounds", True))
        self._sounds_action.triggered.connect(self.set_sounds)
        self._test_action = QAction(TEST_TOAST_TEXT, menu)
        self._test_action.triggered.connect(lambda _checked=False: self.send_test())
        self._send_test_fn = send_test_fn
        self._update_version = ""
        self._update_found.connect(self._show_update)
        menu.addAction(self._update_action)
        menu.addAction(self._add_action)
        menu.addAction(self._sync_action)
        menu.addSeparator()
        menu.addMenu(self.accounts_menu)
        menu.addMenu(self.restore_menu)
        menu.addMenu(self.animations_menu)
        menu.addSeparator()
        menu.addAction(self._reminders_action)
        menu.addAction(self._settings_action)
        menu.addAction(self._sounds_action)
        menu.addAction(self._test_action)
        menu.addAction(self._check_updates_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self._menu = menu  # keep a reference
        menu.aboutToShow.connect(self._update_add_action)
        menu.aboutToShow.connect(self.update_menus)
        self.setContextMenu(menu)
        self.activated.connect(self._on_activated)
        self._add_done.connect(self._finish_add)
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self.check_for_update)
        if update_check_fn is not None:
            self._update_timer.start(updates.CHECK_EVERY_MS)
            QTimer.singleShot(15000, self.check_for_update)   # soon after start-up
        self.update_tooltip()

    def _tray_rect(self):
        return self.geometry()

    def tray_geometry(self):
        """The icon's screen rect (empty when it sits in the overflow flyout)."""
        return self._tray_rect()

    def _on_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_popup()

    def toggle_popup(self) -> None:
        rect = self._tray_rect()
        if self.popup.is_open():
            self.popup.dismiss()        # v0.9.1: with the outro (animations on)
        elif self.popup.recently_dismissed_by_tray_click(rect):
            # The click that deactivated (hid) the popup also reached the tray icon.
            return
        else:
            self._attention = False
            self.update_tooltip()
            self.popup.refresh()
            self.popup.show_near_tray(rect)

    def show_popup(self) -> None:
        """Show the popup (never hides it); used when a second launch was refused.
        Mid-outro it comes back (show_near_tray restores it)."""
        if self.popup.is_open():
            self.popup.raise_()
            self.popup.activateWindow()
            return
        self._attention = False
        self.update_tooltip()
        self.popup.refresh()
        self.popup.show_near_tray(self._tray_rect())

    # -- update check (v0.13.0) -------------------------------------------------
    def check_for_update(self) -> None:
        """Ask for a newer release on a worker thread (never blocks the UI)."""
        if self._update_check_fn is None or not self.settings.check_updates:
            return

        def work() -> None:
            try:
                found = self._update_check_fn()
            except Exception:  # noqa: BLE001
                log.exception("update check failed")
                return
            if found:
                self._update_found.emit(found)
        threading.Thread(target=work, daemon=True, name="update-check").start()

    def _show_update(self, version: str) -> None:
        self._update_version = version
        self._update_action.setText(f"Update available: v{version} (download)")
        self._update_action.setVisible(True)
        if self.settings.notified_update != version:   # tell the owner once per version
            try:
                self.settings.set_notified_update(version)
            except OSError:
                pass
            self.showMessage("SmartCal", f"SmartCal v{version} is available. "
                             "Right-click the tray icon to download it.",
                             QSystemTrayIcon.MessageIcon.Information, 10000)

    def set_sounds(self, enabled: bool) -> None:
        try:
            self.settings.set_sounds(enabled)
        except OSError:
            self._save_failed()
        sounds.set_enabled(self.settings.sounds)
        self._sounds_action.setChecked(self.settings.sounds)
        sounds.play("open")    # a preview when switched on (silent when off)

    def send_test(self) -> None:
        """A reminder-style toast on demand: check that Windows shows it."""
        if self._send_test_fn is not None:
            self._send_test_fn("SmartCal test notification",
                               "If you can see and hear this, meeting reminders will too.", None)

    def set_check_updates(self, enabled: bool) -> None:
        try:
            self.settings.set_check_updates(enabled)
        except OSError:
            self._save_failed()
        self._check_updates_action.setChecked(self.settings.check_updates)
        if self.settings.check_updates:
            self.check_for_update()
        else:
            self._update_action.setVisible(False)

    def update_tooltip(self) -> None:
        now = self.now()
        if now.day != self._icon_day:
            self._icon_day = now.day
            apply_icon(self, now.day)
        nxt = agenda.next_event(self.cache, self.settings, now)
        tip = f"Next: {agenda.describe_next(nxt, now)}" if nxt else "SmartCal"
        if self._attention:
            tip = f"Claude is waiting for your OK\n{tip}"
        self.setToolTip(tip)

    def notify_attention(self, text: str) -> None:
        """Plain-text cue that the chat needs the owner (popup is hidden)."""
        self._attention = True
        self.update_tooltip()
        self.showMessage("SmartCal", text, QSystemTrayIcon.MessageIcon.Information, 10000)

    # -- Accounts ▸ / Restore hidden ▸ ------------------------------------------
    def update_menus(self) -> None:
        """Rebuild the Accounts and Restore hidden submenus from the current state."""
        self._build_accounts_menu()
        self._build_restore_menu()
        self._update_animations_menu()

    def _update_animations_menu(self) -> None:
        mode = getattr(self.settings, "animations", "on")
        for act in self.animations_menu.actions():
            act.setChecked(act.data() == mode)

    def set_animations(self, mode: str) -> None:
        """Animations ▸ in the tray menu: saved and in effect at once."""
        try:
            self.settings.set_animations(mode)
        except OSError:
            self._save_failed()
            self._update_animations_menu()
            return
        motion.set_user_preference(mode)
        log.info(motion.describe_mode())
        self._update_animations_menu()
        if self._on_visibility_changed:
            try:
                self._on_visibility_changed()   # e.g. an open Settings dialog follows
            except Exception:  # noqa: BLE001
                log.exception("refresh after the animations setting failed")

    def _visibility_changed(self) -> None:
        """Something the tray menu changed is shown/hidden now: every view follows."""
        self.popup.refresh()
        self.update_tooltip()
        if self._on_visibility_changed:
            try:
                self._on_visibility_changed()
            except Exception:  # noqa: BLE001
                log.exception("refresh after a visibility change failed")

    def _save_failed(self) -> None:
        self.showMessage("SmartCal", meeting_menus.SAVE_FAILED,
                         QSystemTrayIcon.MessageIcon.Warning)

    def _build_accounts_menu(self) -> None:
        menu = self.accounts_menu
        menu.clear()
        try:
            accounts = list(self._accounts_fn())
        except Exception:  # noqa: BLE001
            log.exception("listing accounts failed")
            accounts = []
        if not accounts:
            none = QAction(NO_ACCOUNTS_TEXT, menu)
            none.setEnabled(False)
            menu.addAction(none)
            return
        for account in accounts:
            act = QAction(menu_text(account), menu)
            act.setCheckable(True)
            act.setChecked(not self.settings.is_account_hidden(account))
            act.setData(account)
            act.setToolTip("Show this account's meetings in SmartCal")
            act.toggled.connect(lambda shown, a=account: self.set_account_shown(a, shown))
            menu.addAction(act)

    def set_account_shown(self, account: str, shown: bool) -> None:
        try:
            self.settings.set_account_hidden(account, not shown)
        except OSError:
            self._save_failed()
            return
        self._visibility_changed()

    def _build_restore_menu(self) -> None:
        menu = self.restore_menu
        menu.clear()
        hidden = list(self.settings.hidden_events.items())
        menu.menuAction().setEnabled(bool(hidden))
        menu.setTitle(RESTORE_TEXT if hidden else NOTHING_HIDDEN_TEXT)
        if not hidden:
            return
        for key, info in reversed(hidden):          # newest first
            act = QAction(restore_label(info), menu)
            act.setData(key)
            act.triggered.connect(lambda _c=False, k=key: self.restore_hidden(k))
            menu.addAction(act)
        menu.addSeparator()
        restore_all = QAction(RESTORE_ALL_TEXT, menu)
        restore_all.triggered.connect(lambda _c=False: self.restore_all_hidden())
        menu.addAction(restore_all)

    def restore_hidden(self, key: str) -> None:
        try:
            self.settings.unhide(key)
        except OSError:
            self._save_failed()
            return
        self._visibility_changed()

    def restore_all_hidden(self) -> None:
        try:
            self.settings.unhide_all()
        except OSError:
            self._save_failed()
            return
        self._visibility_changed()

    def open_settings(self) -> None:
        if self._on_open_settings:
            self._on_open_settings()

    def open_reminders(self) -> None:
        if self.reminders is None:
            return
        from .reminders_dialog import RemindersDialog
        dlg = self._reminders_dialog
        if dialog_visible(dlg):
            dlg.refresh()
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg = RemindersDialog(self.reminders)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        track_dialog(self._reminders_ref, dlg)
        dlg.open_near_tray(self.tray_geometry())     # v0.12.0: no white frame

    @property
    def _reminders_dialog(self):
        return self._reminders_ref[0] if self._reminders_ref else None

    def refresh_reminders(self) -> None:
        if dialog_visible(self._reminders_dialog):
            self._reminders_dialog.refresh()

    # -- Google sign-in ------------------------------------------------------
    def signin_pending(self) -> bool:
        """A sign-in is running and not yet older than the OAuth timeout (+5 s)."""
        return self._adding and \
            self._clock() - self._add_started < google_auth.SIGNIN_DEAD_AFTER

    def _update_add_action(self) -> None:
        self._add_action.setText(CANCEL_TEXT if self.signin_pending() else ADD_TEXT)
        self._add_action.setEnabled(True)

    def _on_add_triggered(self) -> None:
        if self.signin_pending():
            self.cancel_signin()
        else:
            self.add_account()

    def add_account(self, account: str | None = None) -> None:
        """Sign in a new account, or (with `account`) sign that account in again."""
        if self.signin_pending():
            return
        self._add_gen += 1
        gen = self._add_gen
        self._adding = True
        self._add_started = self._clock()
        self._update_add_action()
        self.signin_changed.emit(True)

        def work() -> None:
            status, message = "ok", ""
            try:
                self._add_account_fn(account or "new")
            except google_auth.SignInCancelled:
                status = "cancelled"
            except google_auth.SignInTimedOut:
                status = "timeout"
                log.info("sign-in timed out")
            except BaseException as exc:  # noqa: BLE001 - reported to the user
                log.exception("add account failed")
                status, message = "error", str(exc) or type(exc).__name__
            finally:
                self._add_done.emit(gen, status, message)

        threading.Thread(target=work, daemon=True, name="add-account").start()

    def cancel_signin(self) -> None:
        if not self.signin_pending():
            return
        try:
            self._cancel_signin_fn()
        except Exception:  # noqa: BLE001
            log.exception("cancel sign-in failed")

    def _finish_add(self, gen: int, status: str, message: str) -> None:
        current = gen == self._add_gen   # an older (dead) sign-in finishing late
        try:
            if status == "ok":
                if self._on_accounts_changed:
                    self._on_accounts_changed()  # drop cached clients: new credentials
                self.worker.sync_now()
            elif status == "cancelled":
                if current:
                    self.showMessage("SmartCal", "Sign-in cancelled",
                                     QSystemTrayIcon.MessageIcon.Information)
            elif status == "timeout":
                if current:
                    self.showMessage("SmartCal", google_auth.TIMED_OUT_TEXT,
                                     QSystemTrayIcon.MessageIcon.Information)
            elif current:
                self.showMessage("SmartCal", f"Could not add account: {message}",
                                 QSystemTrayIcon.MessageIcon.Warning)
        except Exception:  # noqa: BLE001
            log.exception("after adding account")
        finally:
            if current:
                self._adding = False
                self._update_add_action()
                self.signin_changed.emit(False)

    def quit(self) -> None:
        """Stop the sync thread and quit. A thread stuck in a request (HTTP timeout is
        20 s) is never terminate()d mid-write: state is flushed and the process exits.
        Every state file is written atomically, so nothing is left half-written.

        The single-instance lock and server are released first: a relaunch during the
        wait below must start a new copy, not hand over to this exiting one."""
        try:
            self.popup.shutdown()       # v0.9.1: hidden at once, never an outro now
        except Exception:  # noqa: BLE001
            log.exception("hiding the popup failed")
        if self._instance is not None:
            try:
                self._instance.release()
            except Exception:  # noqa: BLE001
                log.exception("releasing the single-instance lock failed")
        self.worker.stop()
        if not self.worker.wait(STOP_WAIT_MS):
            log.warning("sync thread did not stop; exiting without waiting for it")
            try:
                self.hide()   # os._exit skips cleanup: remove the icon, no ghost in the tray
            except Exception:  # noqa: BLE001
                log.exception("hiding the tray icon failed")
            try:
                if self._on_before_exit:
                    self._on_before_exit()
                for handler in logging.getLogger().handlers:
                    handler.flush()
            except Exception:  # noqa: BLE001
                log.exception("flush before exit failed")
            self._exit(0)
            return
        self.hide()
        self._quit_app()
