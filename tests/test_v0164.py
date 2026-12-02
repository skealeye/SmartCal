"""v0.16.4: an account whose sign-in expired can be signed in again from Settings."""
from smartcal.db import Cache
from smartcal.settings import Settings
from smartcal.ui.settings_dialog import SettingsDialog
from test_signin import make_signin
from test_tray import build as build_tray


def make_dialog(qtbot, tmp_path, statuses, pending=None):
    reauths = []
    pending = pending if pending is not None else [False]
    dlg = SettingsDialog(Settings(tmp_path / "s.json"), Cache(tmp_path / "c.db"),
                         lambda: ["a@x.com", "b@x.com"], lambda: None, lambda a: None,
                         signin_pending=lambda: pending[0],
                         status_provider=statuses.get, on_reauth=reauths.append)
    qtbot.addWidget(dlg)
    return dlg, reauths


def test_expired_account_has_sign_in_again_button(qtbot, tmp_path):
    dlg, reauths = make_dialog(qtbot, tmp_path, {"a@x.com": "ok", "b@x.com": "reauth"})
    assert set(dlg.reauth_buttons) == {"b@x.com"}
    dlg.reauth_buttons["b@x.com"].click()
    assert reauths == ["b@x.com"]


def test_sign_in_again_disabled_while_a_sign_in_is_pending(qtbot, tmp_path):
    pending = [True]
    dlg, reauths = make_dialog(qtbot, tmp_path, {"a@x.com": "reauth"}, pending)
    assert not dlg.reauth_buttons["a@x.com"].isEnabled()
    pending[0] = False
    dlg.refresh_signin()
    assert dlg.reauth_buttons["a@x.com"].isEnabled()


def test_sync_reauth_relists_only_when_expired_set_changes(qtbot, tmp_path):
    statuses = {"a@x.com": "ok"}
    dlg, _ = make_dialog(qtbot, tmp_path, statuses)
    dlg.account_list.setCurrentRow(1)
    dlg.sync_reauth()                       # nothing changed: selection kept
    assert dlg.account_list.currentRow() == 1
    statuses["a@x.com"] = "reauth"
    dlg.sync_reauth()
    assert set(dlg.reauth_buttons) == {"a@x.com"}
    statuses["a@x.com"] = "ok"              # signed in again: button goes away
    dlg.sync_reauth()
    assert dlg.reauth_buttons == {}


def test_without_on_reauth_falls_back_to_add(qtbot, tmp_path):
    adds = []
    dlg = SettingsDialog(Settings(tmp_path / "s.json"), Cache(tmp_path / "c.db"),
                         lambda: ["a@x.com"], lambda: adds.append(1), lambda a: None,
                         status_provider={"a@x.com": "reauth"}.get)
    qtbot.addWidget(dlg)
    dlg.reauth_buttons["a@x.com"].click()
    assert adds == [1]


def test_signin_with_email_label_preselects_account():
    s, flow = make_signin()
    flow.request.set()
    s.run("b@x.com")
    assert flow.kwargs["login_hint"] == "b@x.com"
    s2, flow2 = make_signin()
    flow2.request.set()
    s2.run("new")
    assert "login_hint" not in flow2.kwargs


def test_tray_add_account_passes_the_account(qtbot, tmp_path):
    labels = []
    tray, _ = build_tray(qtbot, tmp_path, add_account_fn=lambda label: labels.append(label))
    tray.add_account("b@x.com")
    qtbot.waitUntil(lambda: not tray.signin_pending())
    tray.add_account()
    qtbot.waitUntil(lambda: not tray.signin_pending())
    assert labels == ["b@x.com", "new"]
