"""Какие ссылки бот берёт и к какому виду приводит: python -m bot.test_links"""
import os
from pathlib import Path

from . import downloader as d
from .downloader import _proxies, cache_key, extract_url as x

H, R = "a1b2c3d4e5f60718293a4b5c", "d8382b8d886952fed41c001c03228765"
for given, want in {
    "https://youtube.com/shorts/ZA7OnESNEUw?si=abc": "https://www.youtube.com/shorts/ZA7OnESNEUw",
    "смотри https://m.youtube.com/shorts/ZA7OnESNEUw!": "https://www.youtube.com/shorts/ZA7OnESNEUw",
    "https://vk.com/clip-1_2": "https://vk.com/clip-1_2", "https://vk.com/clips-5?z=clip-1_2": "https://vk.com/clip-1_2",
    "https://vkvideo.ru/clip3_4?c=1": "https://vk.com/clip3_4", f"https://rutube.ru/shorts/{R}/": f"https://rutube.ru/video/{R}/",
    f"https://dzen.ru/shorts/{H}?share_to=link": f"https://dzen.ru/video/watch/{H}", "https://ok.ru/clip/123": "https://ok.ru/video/123",
    "https://www.facebook.com/reel/119?mibextid=q": "https://www.facebook.com/reel/119", "https://pin.it/4xb": "https://pin.it/4xb",
    "https://www.facebook.com/share/r/aB1/?x=1": "https://facebook.com/share/r/aB1/", "https://fb.watch/aB-1/": "https://fb.watch/aB-1/",
    "https://ru.pinterest.com/pin/cute-cat--664/": "https://www.pinterest.com/pin/664/", "https://pinterest.co.uk/pin/664": "https://www.pinterest.com/pin/664/",
    "https://vt.tiktok.com/YS/": "https://vt.tiktok.com/YS/", "https://www.instagram.com/reel/A/?igsh=1": "https://www.instagram.com/reel/A/?igsh=1",
    "https://www.youtube.com/watch?v=ZA7OnESNEUw": None, "https://youtu.be/ZA7OnESNEUw": None, "https://vk.com/video-1_2": None,
    f"https://rutube.ru/video/{R}/": None, "https://example.com/youtube.com/x": None, "привет": None, None: None,
}.items():
    assert x(given) == want, (given, x(given))
assert cache_key("https://vk.com/clip-1_2") != cache_key("https://vk.com/clip-1_3")
os.environ.update(YT_PROXIES="http://a:1, direct", RU_PROXIES="")
assert _proxies("https://www.youtube.com/shorts/x") == ["http://a:1", None] and _proxies("https://vk.com/clip1_2") == [None] == _proxies("https://pin.it/x")


class Y:
    """yt-dlp, который отвечает полным адресом с номером ролика после «?»"""
    def __init__(self, o): self.o = o
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def extract_info(self, url, download):
        Path(self.o["outtmpl"].replace("%(id)s.%(ext)s", "v.mp4")).write_bytes(b"x")
        return {"title": "T", "width": 1, "height": 2, "duration": 3, "webpage_url": "https://www.tiktok.com/@a/video/1?x=2" if "tiktok" in url else "https://www.youtube.com/watch?v=ZA7OnESNEUw"}


d.yt_dlp.YoutubeDL = Y
get = lambda u: d.Downloader(None, 50, 1)._ytdlp(u).page_url
assert get("https://www.youtube.com/shorts/ZA7OnESNEUw") == "https://www.youtube.com/shorts/ZA7OnESNEUw"  # номер ролика не теряется
assert get("https://vt.tiktok.com/YS/") == "https://www.tiktok.com/@a/video/1"                          # метки по-прежнему убираются
print("ok")
