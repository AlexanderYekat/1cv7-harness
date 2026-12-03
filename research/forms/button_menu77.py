"""Operate the popup opened by a form button's СписокЗначений.ВыбратьЗначение."""

import ctypes as C
from ctypes import wintypes as W
import time

from form_window77 import on_desktop
from scenario77 import KEYS

MN_GETHMENU = 0x01E1
MF_BYPOSITION = 0x0400
MF_HILITE = 0x0080
MF_SEPARATOR = 0x0800


def popup_window(form, seen):
    candidates = []
    for hwnd in form.top_windows() - seen:
        name = C.create_unicode_buffer(32)
        if (form.user.IsWindowVisible(hwnd) and form.user.GetClassNameW(hwnd, name, len(name))
                and name.value == "#32768"):
            candidates.append(hwnd)
    if len(candidates) > 1:
        raise RuntimeError("more than one new button menu is open")
    return candidates[0] if candidates else None


def menu_handle(form, hwnd):
    ok, menu, _ = form.send(hwnd, MN_GETHMENU, timeout_ms=1000)
    if not ok or not menu:
        raise RuntimeError("the popup has no readable menu")
    return menu


def entries(form, hwnd, menu):
    if menu_handle(form, hwnd) != menu:
        raise RuntimeError("the button menu changed")

    def read():
        u = form.user
        u.GetMenuItemCount.argtypes = [W.HMENU]
        u.GetMenuState.argtypes = [W.HMENU, W.UINT, W.UINT]
        u.GetMenuState.restype = W.UINT
        u.GetMenuStringW.argtypes = [W.HMENU, W.UINT, W.LPWSTR, C.c_int, W.UINT]
        count = u.GetMenuItemCount(menu)
        if not 0 <= count <= 1000:
            raise RuntimeError("invalid button menu size")
        result = []
        for i in range(count):
            flags = u.GetMenuState(menu, i, MF_BYPOSITION)
            title = C.create_unicode_buffer(4098)
            size = u.GetMenuStringW(menu, i, title, len(title), MF_BYPOSITION)
            if flags == 0xffffffff or size > 4096 or (not size and not flags & MF_SEPARATOR):
                raise RuntimeError(f"unreadable button menu item {i}")
            result.append(dict(text=title.value, enabled=not bool(flags & 3), highlighted=bool(flags & MF_HILITE),
                               separator=bool(flags & MF_SEPARATOR), submenu=bool(flags & 0x10)))
        return result

    return on_desktop(form.modal.desktop, read)


def select_index(items, step):
    titles = [entry["text"] for entry in items if not entry["separator"]]
    if "items" in step and step["items"] != titles:
        raise ValueError(f"expected menu {step['items']!r}, opened {titles!r}")
    if "item" not in step:
        return None
    matches = [i for i, entry in enumerate(items) if not entry["separator"] and entry["text"] == step["item"]]
    if len(matches) != 1:
        raise ValueError(f"menu item {step['item']!r} has {len(matches)} matches in {titles!r}")
    index = matches[0]
    if not items[index]["enabled"] or items[index]["submenu"]:
        raise ValueError(f"menu item {step['item']!r} is disabled or opens a submenu")
    return index


def press(form, hwnd, key):
    result = form.post_key(hwnd, *KEYS[key], allow_closed=True)
    if not result.get("returned"):
        raise RuntimeError(f"button menu {key}: {result}")


def highlight(form, hwnd, menu, original, index, stop, deadline):
    """Verify the highlight after each Down. Enter must go to the requested enabled item."""
    def position(items):
        if [i["text"] for i in items] != [i["text"] for i in original]:
            raise RuntimeError("the open button menu changed")
        selected = [n for n, i in enumerate(items) if i["highlighted"]]
        if len(selected) > 1:
            raise RuntimeError("ambiguous highlight in button menu")
        return selected[0] if selected else None

    items = entries(form, hwnd, menu)
    visited = set()
    while position(items) != index:
        before = position(items)
        if before in visited:
            raise RuntimeError("the requested menu item could not be highlighted")
        visited.add(before)
        press(form, hwnd, "down")
        while position(items) == before:
            if time.monotonic() >= deadline or stop.wait(0.02):
                raise RuntimeError("the button menu highlight did not move")
            items = entries(form, hwnd, menu)
    if not items[index]["enabled"] or items[index]["submenu"] or items[index]["separator"]:
        raise RuntimeError("the highlighted command is unavailable")


def handle(form, step, record, pending, seen, timeout, stop):
    deadline = time.monotonic() + timeout
    hwnd = menu = None
    try:
        while hwnd is None:
            hwnd = popup_window(form, seen)
            if hwnd is not None:
                break
            if pending.done() or form.modal_window(seen) or time.monotonic() >= deadline or stop.wait(0.025):
                raise RuntimeError("button did not open a native popup menu")
        menu = menu_handle(form, hwnd)
        items = record["menu_items"] = entries(form, hwnd, menu)
        index = select_index(items, step)
        if index is not None:
            highlight(form, hwnd, menu, items, index, stop, deadline)
            press(form, hwnd, "enter")
            record["selected_index"] = index
        else:
            press(form, hwnd, "escape")
        while form.alive(hwnd) and form.user.IsWindowVisible(hwnd):
            if time.monotonic() >= deadline or stop.wait(0.025):
                raise RuntimeError("button menu stayed open after the key")
        record["menu_closed"] = True
    except (RuntimeError, OSError, ValueError) as exc:
        record["refused"] = str(exc)
        try:
            if (hwnd and popup_window(form, seen) == hwnd
                    and (menu is None or menu_handle(form, hwnd) == menu)):
                press(form, hwnd, "escape")
        except (RuntimeError, OSError) as cleanup:
            record["menu_cleanup_error"] = str(cleanup)
