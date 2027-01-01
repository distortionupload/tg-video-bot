"""Смена аккаунтов Instagram: python -m bot.test_accounts (без сети)."""
import tempfile
from pathlib import Path

from . import accounts as a, alerts

sent = []
alerts._send = lambda t: sent.append(t)
C = lambda uid, mark="x": f".instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\t{uid}%3A{mark}\n.instagram.com\tTRUE\t/\tTRUE\t0\tds_user_id\t{uid}\n"
said = {}
a.probe = lambda p: said[a.account_id(p.read_text())]


def fresh(*ids):
    sent.clear(); alerts._last.clear(); said.clear()
    x = a.Accounts(Path(tempfile.mkdtemp()) / "cookies.txt")
    for i in ids:
        x.add(C(i)); said[i] = "ok"
    return x


assert a.account_id(C("111")) == "111" and a.account_id("#HttpOnly_" + C("7")) == "7" and a.account_id("a\tb") is None
J = a.judge
assert J("https://www.instagram.com/accounts/edit/", '"viewerId":"5"', "5") == "ok" and J("https://www.instagram.com/accounts/login/?next=x", "", "5") == "out"
assert J("https://www.instagram.com/accounts/suspended/", '"viewerId":"5"', "5") == "check" and J("https://www.instagram.com/x", "", "5") == "unknown"
x = fresh("111", "222")
assert x.current() == "111" and x.spares() == ["222"] and x.file()
two = str(x.dir / "222.txt")
assert x.failed() == two == x.failed() and x.current() == "111" and not sent   # пост не виден рабочему: пробуем запасной, не меняя рабочий
x.states["222"] = "check"; assert x.failed() is None; x.states["222"] = "ok"
assert x.add(C("111", "new")) == ("111", True) and "new" in x.active.read_text() and x.spares() == ["222"]  # свежий файл того же
x.checked = 0; said["111"] = "out"
assert x.failed() == str(x.active) and x.current() == "222" and x.spares() == ["111"] and len(sent) == 1  # истёк: запасной
assert "new" in (x.dir / "111.txt").read_text() and a.Accounts(x.active).states == {"111": "out", "222": "ok"}
assert x.add(C("111", "3")) == ("111", False) and x.states["111"] == "ok"
x = fresh("111", "222"); said["111"] = "check"
assert x.failed() is None and x.current() == "111" and x.file() is None and "проверку" in sent[0] and "другой аккаунт" in sent[0] and "Загрузите" not in sent[0] and x.failed() is None                    # блокировка: сам не меняет
x.checked = 0; assert not x.failed() and len(sent) == 1
x.activate("222"); assert x.file() and x.current() == "222"; x.worked(); assert "снова" in sent[-1]
x = fresh("111"); said["111"] = "out"; assert not x.failed() and "Загрузите новые куки" in sent[0] and "…111: вход истёк" in sent[0] and x.file() is None
alerts._last.clear(); assert x.failed() is None and len(sent) == 2                                     # напоминает, пока куки не загружены
x = fresh("111", "222"); said.update({"111": "out", "222": "check"}); assert not x.failed()
assert "…111: вход истёк (рабочий)" in sent[-1] and "…222: заблокирован" in sent[-1] and "Загрузите новые куки" in sent[-1]
x = fresh("111", "222"); said["222"] = "out"; p = x.failed(); x.spare_failed(p); x.spare_failed(p)
assert len(sent) == 1 and "запасной аккаунт …222" in sent[0] and x.failed() is None and x.file()
x = fresh("111"); said["111"] = "out"; x.failed()
assert x.add(C("333")) == ("333", True) and x.file() and x.spares() == ["111"]                            # новый сразу в работу
x = fresh("111"); said["111"] = "unknown"; assert not x.failed() and x.file() and not sent                # сбой сети ни на что не влияет
from .downloader import DownloadError, Downloader

d = Downloader(Path(tempfile.mkdtemp()) / "cookies.txt", 50, 1); used = []
for i in ("111", "222"):
    d.accounts.add(C(i)); said[i] = "ok"
def once(url):
    used.append(a.account_id(Path(d._cookies).read_text()))
    if used[-1] == "111": raise DownloadError("нет", ig_login=url != "limit")
    return "видео"
d._download_once = once
assert d._download_sync("пост") == "видео" and used == ["111", "222"] and a.account_id(Path(d._cookies).read_text()) == "111"
try: d._download_sync("limit"); raise SystemExit("лимит обойдён")
except DownloadError: assert used[2:] == ["111"]
said["111"] = "check"; d.accounts.checked = 0
try: d._download_sync("пост"); raise SystemExit("блокировка обойдена")
except DownloadError: assert used[3:] == ["111"]
assert oct(x.active.stat().st_mode)[-3:] == "600"
print("ok")
