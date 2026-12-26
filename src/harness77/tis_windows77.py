"""1C 7.70.027 DBF. Only messages to the retained process on its private desktop."""
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import subprocess
import sys
import time

from . import native_runtime77
from .doctor_windows77 import WindowsInspector
from .report77 import sha256_file
from .tis77 import CONFIGURATION, EXE_SHA, require

registered = WindowsInspector().registered
WM_COMMAND, WM_CLOSE = 0x111, 0x10
LOAD, SAVE = 33206, 57603


def _runtime():
    runtime = native_runtime77.HERE / "_native"
    if runtime.exists():
        native_runtime77.inspect_runtime("forms")
    else:
        runtime = native_runtime77.HERE.parents[1] / "research"
        require((runtime / "platform77/desktop77.py").is_file(), "отсутствует нативный пакет harness77")
    for folder in ("forms", "platform77"):
        if str(runtime / folder) not in sys.path:
            sys.path.insert(0, str(runtime / folder))
    import desktop77
    import form_window77
    import win32_session77
    return desktop77, form_window77, win32_session77


class Session:
    def __init__(self, proc, form):
        self.proc, self.form, self.modal, self.api = proc, form, form.modal, form.user
        self.main = None
        self.api.GetMenu.argtypes = [W.HWND]
        self.api.GetMenu.restype = self.api.GetSubMenu.restype = W.HMENU
        self.api.GetSubMenu.argtypes = [W.HMENU, C.c_int]
        self.api.GetMenuItemCount.argtypes = [W.HMENU]
        self.api.GetMenuItemID.argtypes = [W.HMENU, C.c_int]
        self.api.GetMenuStringW.argtypes = [W.HMENU, W.UINT, W.LPWSTR, C.c_int, W.UINT]
        self.api.GetMenuState.argtypes = [W.HMENU, W.UINT, W.UINT]

    def menu(self, handle):
        for i in range(self.api.GetMenuItemCount(handle)):
            child = self.api.GetSubMenu(handle, i)
            if child:
                yield from self.menu(child)
            else:
                caption = C.create_unicode_buffer(256)
                self.api.GetMenuStringW(handle, i, caption, 256, 0x400)
                yield (self.api.GetMenuItemID(handle, i), caption.value.replace("&", "").split("\t")[0],
                       not self.api.GetMenuState(handle, i, 0x400) & 3)

    def command(self, code, caption):
        items = self.menu(self.api.GetMenu(self.main))
        require((code, caption, True) in items, "нет доступной команды " + caption)
        require(self.api.IsWindowEnabled(self.main) and self.form.post(self.main, WM_COMMAND, code)[0],
                "не удалось отправить команду " + caption)

    def windows(self):
        require(self.proc.poll() is None, "1С завершилась до подтверждения операции")
        self.modal.verify()
        try:
            handles = self.modal.enumerate()
        except OSError as error:
            # A brand-new private desktop may still have zero windows. Retry
            # on the outer bounded wait only if EnumDesktopWindows set no error.
            if self.main is None and getattr(error, "winerror", None) == 0:
                return
            raise
        for hwnd in handles:
            if self.modal.owner(hwnd) != (self.proc.pid, self.proc.thread_id) or not self.api.IsWindowVisible(hwnd):
                continue
            cls, title = C.create_unicode_buffer(100), C.create_unicode_buffer(512)
            self.api.GetClassNameW(hwnd, cls, len(cls))
            self.api.GetWindowTextW(hwnd, title, len(title))
            if cls.value == "#32770" and self.api.IsWindowEnabled(hwnd):
                yield self.form.window_record(hwnd)
            if title.value.startswith(("Конфигуратор - " + CONFIGURATION, "1С:Предприятие")):
                self.main = hwnd

    def wait(self, title=None, *, changed=None, timeout=120):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            time.sleep(0.15)
            for window in self.windows():
                if title and window["text"] == title:
                    return window
                raise ValueError("1С: " + message(window))
            if not title and self.main and self.api.IsWindowEnabled(self.main):
                if changed is None or any(i >= 65280 and name.endswith("Конфигурация" + (" *" if changed else ""))
                                          for i, name, _ in self.menu(self.api.GetMenu(self.main))):
                    return
        raise TimeoutError("нет подтверждения 1С: " + (title or "состояние конфигурации"))

    def button(self, window, number, caption):
        button = control(window, "Button", number)
        require(button["text"].replace("&", "") == caption, "неожиданная кнопка " + button["text"])
        hwnd = window["hwnd"]
        require(self.form.alive(hwnd) and self.form.alive(button["hwnd"]) and
                self.api.GetParent(button["hwnd"]) == hwnd and self.api.IsWindowEnabled(hwnd)
                and self.api.IsWindowEnabled(button["hwnd"]) and self.api.IsWindowVisible(hwnd),
                "диалог уже закрыт или заблокирован")
        require(self.form.post(hwnd, WM_COMMAND, number, button["hwnd"])[0], "ошибка ответа " + caption)
        end = time.monotonic() + 10
        while self.form.alive(hwnd) and self.api.IsWindowVisible(hwnd) and time.monotonic() < end:
            time.sleep(0.05)

    def send(self, hwnd, code, index=0, param=0):
        ok, result, _ = self.form.send(hwnd, code, index, param)
        require(ok, "нет ответа элемента Конфигуратора")
        return result

    def select_file(self, path):
        window = self.wait("Открыть файл конфигурации")
        editor = control(window, "Edit", 1152)["hwnd"]
        value = C.create_unicode_buffer(str(path))
        self.send(editor, 0xC, 0, C.addressof(value))
        require(self.form.text(editor) == str(path), "не подтвердился путь к загружаемому MD")
        self.button(window, 1, "Открыть")

    def plan(self, window):
        box = control(window, "ListBox", 1000)["hwnd"]
        size = self.send(box, 0x18B)
        require(size == 3, f"ожидалось три строки в плане, получено {size}")
        lines = []
        for i in range(size):
            length = self.send(box, 0x18A, i)
            require(0 < length <= 2048, "неподдерживаемая строка плана")
            value = C.create_unicode_buffer(length + 1)
            require(self.send(box, 0x189, i, C.addressof(value)) <= length, "план не прочитан")
            lines.append(" ".join(value.value.split()))
        return lines


def control(window, cls, number):
    items = [c for c in window["children"] if c["class"] == cls and c["id"] == number
             and c["visible"] and c["enabled"]]
    require(len(items) == 1, f"в окне {window['text']} нет однозначного {cls} {number}")
    return items[0]


def message(window):
    return " ".join(" ".join(c["text"] for c in window["children"] if c["class"] == "Static").split()) or window["text"]


@contextmanager
def session(exe, dest, user, mode):
    desktop, windows, api = _runtime()
    require(sha256_file(exe) == EXE_SHA and registered(dest), "изменились платформа или регистрация пути")
    with desktop.PrivateDesktop() as desk, open(os.devnull, "wb") as output:
        proc = desktop.DesktopProcess([exe, mode, "/D" + str(dest), "/N" + user, "/P"],
                                      desk.name, output, cwd=str(exe.parent))
        try:
            identity = api.process_identity(proc._handle)
            require(Path(identity["image"]) == exe, "не совпал процесс 1С")
            server = dict(identity, ownership_verified=True, pid=proc.pid)
            form = windows.OwnedForm(proc._handle, server, proc.thread_id, desk.name, desk.name)
            ui = Session(proc, form)
            yield ui
            if proc.poll() is None:
                require(ui.main and form.post(ui.main, WM_CLOSE)[0], "1С не получила команду закрытия")
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    raise TimeoutError("1С не закрылась штатно") from None
            require(proc.returncode == 0, f"ненулевой код 1С {proc.returncode}")
        finally:
            # Never search for or stop another session. This handle came from this CreateProcess call.
            if proc.poll() is None:
                try:
                    proc.kill()
                except PermissionError:
                    # Windows may return ERROR_ACCESS_DENIED while the application is exiting.
                    if proc.poll() is None:
                        proc.wait(2)
                proc.wait(10)


def validate_plan(lines, attr):
    expected = [ "Анализ изменений в структуре информации.",
                 f"Справочник {attr['catalog']} - новый реквизит - {attr['name']}.",
                 f"Обработка справочника: {attr['catalog']}"]
    require(lines == expected, f"план Конфигуратора не совпал с проектом: {lines!r}")


def configure(exe, dest, user, candidate, report, accept):
    with session(exe, dest, user, "CONFIG") as ui:
        ui.wait()
        report["platform_checked"] = True
        ui.command(LOAD, "Загрузить измененную конфигурацию...")
        require(sha256_file(candidate) == report["candidate_sha256"], "MD изменился перед загрузкой")
        ui.select_file(candidate)
        ui.wait(changed=True)
        report.update(loaded=True, stage="reorganization")
        ui.command(SAVE, "Сохранить")
        confirm = ui.wait("Конфигуратор")
        require(message(confirm).startswith("При сохранении метаданных будет произведен анализ сделанных изменений"),
                "1С: " + message(confirm))
        ui.button(confirm, 6, "Да")
        window = ui.wait("Реорганизация информации", timeout=600)
        lines = report["platform_plan"] = ui.plan(window)
        attr = report["plan"]["attribute"]
        validate_plan(lines, attr)
        require(sha256_file(candidate) == report["candidate_sha256"], "MD изменился при загрузке")
        if not accept:
            ui.button(window, 2, "Отмена")
            raise ValueError("отказ от реорганизации, в Конфигураторе нажата Отмена")
        ui.button(window, 1, "Принять")
        complete = ui.wait("Конфигуратор", timeout=600)
        result = report["platform_message"] = message(complete)
        require(result == "Реорганизация информации закончена!", "1С: " + result)
        ui.button(complete, 2, "OK")
        ui.wait(changed=False)
    report["reorganized"] = True


def exercise(exe, dest, user, candidate, report):
    from .tis_offline77 import exercise as run
    run(exe, dest, user, candidate, report)
