"""Hotkey bindings: parsing, registration with custom keys, and the unavailable-key message."""
import ctypes
import queue
import threading

import pytest

from agent_tts import hotkeys


def test_defaults_read_as_win_function_keys():
    assert {n: hotkeys.format_binding(*b) for n, b in hotkeys.DEFAULT_BINDINGS.items()} == {
        "start": "Win+F8", "stop": "Win+F9", "skip": "Win+F10", "flush": "Win+F7"}


def test_defaults_follow_their_own_rules_and_are_distinct():
    for name, binding in hotkeys.DEFAULT_BINDINGS.items():
        assert hotkeys.parse_binding(hotkeys.format_binding(*binding)) == binding, name
        assert hotkeys.default_label(name) == hotkeys.format_binding(*binding)
    assert len(set(hotkeys.DEFAULT_BINDINGS.values())) == len(hotkeys.DEFAULT_BINDINGS)
    assert all(mods == hotkeys.MOD_WIN for mods, _ in hotkeys.DEFAULT_BINDINGS.values())


@pytest.mark.parametrize("spec", ["Ctrl+Shift+,", "Win+F8", "Ctrl+Alt+F5", "Win+Up", "Alt+7", "Ctrl+Shift+Space", "Shift+F5"])
def test_parse_and_format_round_trip(spec):
    assert hotkeys.format_binding(*hotkeys.parse_binding(spec)) == spec


@pytest.mark.parametrize("spec", ["", "Shift", "Ctrl+", "F5", "A", "Ctrl+Hyper+A", "Ctrl+Q+R", "Ctrl+Nope",
                                  "Shift+A", "Ctrl+C", "Ctrl+Z", "Ctrl+Backspace", "Alt+F4", "Alt+Space",
                                  "Ctrl+Shift+F12", "Ctrl+Alt+Q", "Ctrl+Alt+Shift+7"])
def test_bad_bindings_are_rejected(spec):
    with pytest.raises(ValueError):
        hotkeys.parse_binding(spec)


def run_register(monkeypatch, bindings=None, fail=(), **handlers):
    """Register against a fake user32 and return the RegisterHotKey calls and error messages."""
    messages = queue.Queue()
    calls, errors = [], []
    done = threading.Event()
    expected = len(handlers) + 2  # skip and flush are always given

    class FakeUser32:
        def PeekMessageW(self, *args):
            return 0

        def RegisterHotKey(self, hwnd, ident, mods, vk):
            calls.append((ident, mods, vk))
            if len(calls) == expected - sum(1 for b in (bindings or {}).values() if b is None):
                done.set()
            return 0 if ident in fail else 1

        def UnregisterHotKey(self, hwnd, ident):
            return 1

        def PostThreadMessageW(self, tid, message, *args):
            messages.put(message)
            return 1

        def GetMessageW(self, ptr, *args):
            message = messages.get(timeout=1)
            msg = ctypes.cast(ptr, ctypes.POINTER(hotkeys.wintypes.MSG)).contents
            msg.message = message
            return 0 if message == hotkeys.WM_QUIT else 1

    monkeypatch.setattr(hotkeys, "_user32", FakeUser32())
    hotkeys.register(lambda: None, lambda: None, errors.append, bindings=bindings, **handlers)
    assert done.wait(1)
    hotkeys.unregister()
    return calls, errors


def test_custom_bindings_are_registered_and_unbound_actions_are_skipped(monkeypatch):
    bindings = {"start": hotkeys.parse_binding("Ctrl+Alt+F5"), "stop": None}
    calls, errors = run_register(monkeypatch, bindings, on_start=lambda: None, on_stop=lambda: None)
    by_id = {ident: (mods & ~hotkeys.MOD_NOREPEAT, vk) for ident, mods, vk in calls}
    assert by_id[3] == hotkeys.parse_binding("Ctrl+Alt+F5")
    assert 4 not in by_id  # stop is unbound
    assert by_id[1] == hotkeys.DEFAULT_BINDINGS["skip"] and by_id[2] == hotkeys.DEFAULT_BINDINGS["flush"]
    assert all(mods & hotkeys.MOD_NOREPEAT for _, mods, _ in calls) and not errors


def test_actions_without_a_handler_never_claim_their_keys(monkeypatch):
    calls, _ = run_register(monkeypatch)
    assert sorted(ident for ident, _, _ in calls) == [1, 2]  # the CLI and Tk have no start or stop


def test_unavailable_key_is_reported_with_its_combination(monkeypatch):
    calls, errors = run_register(monkeypatch, fail=(3,), on_start=lambda: None)
    assert len(errors) == 1
    assert "Start hotkey Win+F8" in errors[0] and "Hotkeys" in errors[0]


@pytest.mark.parametrize("spec", ["MouseMiddle", "Mouse4", "Mouse5", "Ctrl+MouseLeft",
                                  "Shift+MouseRight", "Ctrl+Alt+Mouse4", "Win+Mouse5"])
def test_mouse_bindings_round_trip(spec):
    assert hotkeys.format_binding(*hotkeys.parse_binding(spec)) == spec


@pytest.mark.parametrize("spec", ["MouseLeft", "MouseRight"])
def test_primary_mouse_buttons_require_modifier(spec):
    with pytest.raises(ValueError, match="Include Ctrl"):
        hotkeys.parse_binding(spec)


def test_mouse_hook_matches_exact_modifiers_and_consumes_click_pair(monkeypatch):
    posted = []
    held = set()

    class User32:
        def GetAsyncKeyState(self, key):
            return 0x8000 if key in held else 0

        def PostThreadMessageW(self, *args):
            posted.append(args)
            return 1

        def CallNextHookEx(self, *args):
            return 42

    monkeypatch.setattr(hotkeys, "_user32", User32())
    hook = hotkeys._mouse_hook({(hotkeys.MOD_CTRL, 5): 1, (0, 4): 2}, 123)
    data = hotkeys._MouseData()
    data.mouseData = 1 << 16
    ptr = ctypes.addressof(data)
    assert hook(-1, 0x20B, ptr) == 42
    assert hook(0, 0x20B, ptr) == 42  # no Ctrl
    held.update([0x11, 0x10])
    assert hook(0, 0x20B, ptr) == 42  # extra Shift does not match
    held.remove(0x10)
    data.flags = 1
    assert hook(0, 0x20B, ptr) == 42  # injected input
    data.flags = 0
    assert hook(0, 0x20B, ptr) == 1
    assert hook(0, 0x20B, ptr) == 1  # one action per click
    held.clear()  # release modifier before the button
    assert hook(0, 0x20C, ptr) == 1
    assert hook(0, 0x20C, ptr) == 42
    assert posted == [(123, hotkeys.WM_MOUSE_ACTION, 1, 0)]
    data.mouseData = 2 << 16
    assert hook(0, 0x20B, ptr) == 42  # other side button
    assert hook(0, 0x207, ptr) == 1
    assert hook(0, 0x208, ptr) == 1
    assert posted[-1] == (123, hotkeys.WM_MOUSE_ACTION, 2, 0)
    assert hook(0, 0x200, 0) == 42  # movement does not dereference data


@pytest.mark.parametrize("install_ok", [True, False])
def test_mouse_registration_dispatch_and_cleanup(monkeypatch, install_ok):
    messages = queue.Queue()
    ready = threading.Event()
    fired = threading.Event()
    calls, errors = [], []

    class User32:
        def PeekMessageW(self, *args):
            return 0

        def RegisterHotKey(self, *args):
            pytest.fail("Mouse buttons must not use RegisterHotKey")

        def SetWindowsHookExW(self, kind, callback, module, tid):
            calls.append(("install", kind, tid))
            ready.set()
            return 99 if install_ok else 0

        def UnhookWindowsHookEx(self, hook):
            calls.append(("unhook", hook))
            return 1

        def PostThreadMessageW(self, tid, message, ident, *args):
            messages.put((message, ident))
            return 1

        def GetMessageW(self, ptr, *args):
            message, ident = messages.get(timeout=2)
            msg = ctypes.cast(ptr, ctypes.POINTER(hotkeys.wintypes.MSG)).contents
            msg.message, msg.wParam = message, ident
            return 0 if message == hotkeys.WM_QUIT else 1

    fake = User32()
    monkeypatch.setattr(hotkeys, "_user32", fake)
    hotkeys.register(fired.set, lambda: None, errors.append,
                     bindings={"skip": (0, 5), "flush": None})
    try:
        assert ready.wait(1)
        if install_ok:
            fake.PostThreadMessageW(0, hotkeys.WM_MOUSE_ACTION, 1)
            assert fired.wait(1)
    finally:
        hotkeys.unregister()
    assert not hotkeys._thread.is_alive()
    assert calls == ([("install", 14, 0), ("unhook", 99)] if install_ok else [("install", 14, 0)])
    assert bool(errors) is not install_ok
