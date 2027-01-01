"""Аккаунты Instagram: рабочий (cookies.txt) и запасные (accounts/<id>.txt).

* Вход истёк — бот сам берёт запасной аккаунт и сообщает админу.
* Вход в порядке, но пост не показали (закрытый автор) — эту ссылку пробуем и через запасной, рабочий остаётся прежним.
* Instagram заблокировал аккаунт, просит проверку или ограничил запросы — вход отключается и решает админ.
  Сам на другой аккаунт бот тогда не переходит: это обход блокировки, и второй пропадёт так же.
Проверка идёт только после отказа, не чаще раза в 10 минут.
"""
import http.cookiejar
import json
import logging
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .alerts import alert, clear

log = logging.getLogger(__name__)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/142.0.0.0 Safari/537.36")
STATES = {"ok": "✅ работает", "out": "🔑 вход истёк", "check": "⛔ заблокирован или нужна проверка", "unknown": "❔ не удалось проверить"}


def normalize(text: str) -> str:
    return text if text.lstrip().startswith("#") else "# Netscape HTTP Cookie File\n" + text


def account_id(text: str) -> str | None:
    """id аккаунта, если в файле есть вход в Instagram"""
    c = {}
    for line in text.splitlines():
        p = line.removeprefix("#HttpOnly_").split("\t")
        if len(p) >= 7 and p[0].endswith("instagram.com"):
            c[p[5]] = p[6].strip()
    uid = c.get("ds_user_id") or c.get("sessionid", "").split("%3A")[0]
    return uid if c.get("sessionid") and uid.isdigit() else None


def probe(path: Path) -> str:
    """Что Instagram думает об этом входе: ok | out | check | unknown"""
    jar = http.cookiejar.MozillaCookieJar()
    try:
        text = normalize(path.read_text(encoding="utf-8"))
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(text)
        try:
            jar.load(f.name, ignore_discard=True, ignore_expires=True)
        finally:
            os.unlink(f.name)
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with opener.open(urllib.request.Request("https://www.instagram.com/accounts/edit/", headers={"User-Agent": UA}), timeout=20) as r:
            return judge(r.url, r.read().decode("utf-8", "replace"), account_id(text))
    except (OSError, ValueError, http.cookiejar.LoadError) as e:
        log.info("instagram probe: %s", type(e).__name__)
        return "unknown"


def judge(url: str, body: str, uid: str | None) -> str:
    if any(x in url for x in ("/suspended", "/challenge", "/disabled", "/consent", "/checkpoint")):
        return "check"
    if "/accounts/login" in url or '"viewerId":null' in body:
        return "out"
    return "ok" if uid and (f'"viewerId":"{uid}"' in body or f'"id":"{uid}"' in body) else "unknown"


class Accounts:
    def __init__(self, active: Path):
        self.active, self.dir = active, active.parent / "accounts"
        self.state_file = active.parent / "accounts.json"
        self.lock, self.checked, self.spare_checked, self.last = threading.RLock(), 0.0, 0.0, ""
        try:
            self.states = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            self.states = {}

    def _write(self, path: Path, text: str) -> None:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(path)

    def _set(self, uid: str, state: str) -> None:
        self.states[uid] = state
        self._write(self.state_file, json.dumps(self.states))

    def current(self) -> str | None:
        try:
            return account_id(self.active.read_text(encoding="utf-8"))
        except OSError:
            return None

    def file(self) -> str | None:
        """cookies.txt, если этим входом сейчас можно пользоваться"""
        uid = self.current()
        return str(self.active) if uid and self.states.get(uid, "ok") not in ("out", "check") else None

    def spares(self) -> list[str]:
        cur = self.current()
        return sorted(p.stem for p in self.dir.glob("*.txt") if p.stem != cur) if self.dir.is_dir() else []

    def _path(self, uid: str) -> Path:
        return self.active if uid == self.current() else self.dir / f"{uid}.txt"

    def check(self, uid: str) -> str:
        s = probe(self._path(uid))
        with self.lock:
            if s != "unknown":
                self._set(uid, s)
        return s

    def activate(self, uid: str) -> None:
        with self.lock:
            cur = self.current()
            if uid == cur:
                return
            new = self.dir / f"{uid}.txt"
            text = new.read_text(encoding="utf-8")
            if cur:  # прежний становится запасным вместе со свежими cookies
                self._write(self.dir / f"{cur}.txt", self.active.read_text(encoding="utf-8"))
            self._write(self.active, text)
            new.unlink()
            log.info("instagram account switched to ...%s", uid[-3:])

    def add(self, text: str) -> tuple[str, bool]:
        """(id, стал ли рабочим). Тот же аккаунт обновляется, новый становится запасным, если рабочий в порядке."""
        uid = account_id(text)
        assert uid
        with self.lock:
            ready = self.file()
            self.states.pop(uid, None)
            self._write(self._path(uid), normalize(text))
            self._set(uid, "ok")
            if not ready:
                self.activate(uid)
            return uid, uid == self.current()

    def second(self) -> str | None:
        """Файл исправного запасного аккаунта"""
        return next((str(self.dir / f"{u}.txt") for u in self.spares() if self.states.get(u) == "ok"), None)

    def failed(self) -> str | None:
        """Instagram отказал со входом. Проверить вход и вернуть cookies, с которыми стоит повторить, или None."""
        with self.lock:
            uid = self.current()
            if not uid or not self.file():
                self._report()
                return None
            if time.time() - self.checked < 600:
                return self.second() if self.last == "ok" else None
            self.checked = time.time()
            s = self.last = self.check(uid)
            if s == "ok":  # аккаунт исправен, значит, пост не виден именно ему
                return self.second()
            if s == "check":
                self._report()
            if s != "out":
                return None
            for other in self.spares():
                if self.states.get(other, "ok") == "ok" and self.check(other) == "ok":
                    self.activate(other)
                    alert("ig-switch", f"🔄 Вход в Instagram у аккаунта …{uid[-3:]} истёк, перешёл на запасной …{other[-3:]}. "
                                       "Всё работает. Когда будет время, пришлите мне новый cookies.txt от первого.")
                    return str(self.active)
            self._report()
            return None

    def _report(self) -> None:
        """Войти больше не с чем: сказать админу, что с каждым аккаунтом и что делать."""
        cur, names = self.current(), {"ok": "исправен", "out": "вход истёк", "check": "заблокирован или просит проверку"}
        rows = [f"…{u[-3:]}: {names.get(self.states.get(u), 'не проверен')}" + (" (рабочий)" if u == cur else "")
                for u in ([cur] if cur else []) + self.spares()]
        text = "❌ Instagram: рабочий вход пропал. Сторис и посты не скачиваются, открытые Reels продолжают.\n\n" + "\n".join(rows or ["Аккаунтов нет."])
        if self.states.get(cur) == "check":
            text += "\n\nРабочий аккаунт: откройте под ним Instagram, пройдите проверку и нажмите «Проверить» в /cookies."
            if self.second():
                text += " Или выберите там другой аккаунт: сам я после блокировки не переключаюсь."
        if not self.second():
            text += "\n\nЗагрузите новые куки: войдите в Instagram в браузере, выгрузите cookies.txt и пришлите файл сюда."
        alert("ig", text)

    def spare_failed(self, path: str) -> None:
        """Запасной тоже отказал: проверить и его, чтобы о мёртвом входе не узнать в последний момент."""
        uid = Path(path).stem
        with self.lock:
            if path == str(self.active) or time.time() - self.spare_checked < 600:
                return
            self.spare_checked = time.time()
            s = self.check(uid)
            if s in ("out", "check"):
                alert("ig-spare", f"⚠️ Instagram: запасной аккаунт …{uid[-3:]} больше не годится: "
                                  + ("вход истёк" if s == "out" else "он заблокирован или просит проверку")
                                  + ". Рабочий пока в порядке.\n\nЗагрузите новые куки для запасного: пришлите сюда файл cookies.txt.")

    def worked(self) -> None:
        clear("ig", "✅ Instagram снова работает.")
