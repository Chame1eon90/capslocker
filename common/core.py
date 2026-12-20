# -*- coding: utf-8 -*-
"""
WoW-переводчик чата: русский <-> английский.

Режимы: Авто (онлайн, без интернета -> офлайн), Только онлайн, Только офлайн.
• Горячая клавиша (по умолчанию F9): берёт фразу из чата игры, переводит
  RU -> EN и вставляет обратно.
• Входящие: скопируй английский текст (Ctrl+C) — перевод на русский
  появится в окне программы.
• В окне программы можно писать на любом из двух языков — направление
  определяется само.
"""
import hashlib
import tempfile
import json
import os
import re
import socket
from collections import Counter
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile

APP_NAME = "Капслокер"
if sys.platform == "darwin":
    _BASE = os.path.expanduser("~/Library/Application Support")
    # сертификаты для HTTPS (в собранной программе для macOS их нет «из коробки»)
    try:
        import ssl as _ssl
        import certifi as _certifi
        _CTX = _ssl.create_default_context(cafile=_certifi.where())
        _ssl._create_default_https_context = lambda *a, **k: _CTX
    except Exception:
        pass
else:
    _BASE = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
DATA_DIR = os.path.join(_BASE, "Capslocker")
OLD_DATA_DIR = os.path.join(_BASE, "WowTranslator")
OLD_CAPS_DIR = os.path.join(_BASE, "CapsFix")
# переезд со старого «WoW Переводчика»: модели и настройки не нужно качать заново
if not os.path.isdir(DATA_DIR) and os.path.isdir(OLD_DATA_DIR):
    try:
        os.rename(OLD_DATA_DIR, DATA_DIR)
    except Exception:
        pass
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
LOG_FILE = os.path.join(DATA_DIR, "log.txt")

MODEL_INDEX_URL = "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json"
MODEL_FALLBACK_URLS = {
    ("ru", "en"): "https://argos-net.com/v1/translate-ru_en-1_9.argosmodel",
    ("en", "ru"): "https://argos-net.com/v1/translate-en_ru-1_9.argosmodel",
}

WOW_CHAT_LIMIT = 255

DEFAULT_SETTINGS = {
    "mode": "auto",          # auto | online | offline
    "hotkey": "f9",
    "auto_send": False,      # нажимать Enter после вставки
    "watch_clipboard": True, # переводить скопированный английский текст
    "clip_ru2en": False,     # режим «без нажатий»: скопированный русский → английский в буфере
    "clip_ru2en_only": "",   # …только в этих программах (пусто — везде)
    "keep_on_top": True,
    "offline_engine": "fast",
    "unload_minutes": 10,
    "glossary": None,
    "spell_punct": False,
    "punct_only": "",
    "online_service": "google",
    "online_fallback": True,
}

os.makedirs(DATA_DIR, exist_ok=True)

CYR = re.compile(r"[А-Яа-яЁё]")
LAT = re.compile(r"[A-Za-z]")


LOG_MAX_BYTES = 512 * 1024   # журнал не больше ~0,5 МБ: старая часть уходит в log.old.txt


def log(msg):
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
            old = os.path.join(DATA_DIR, "log.old.txt")
            if os.path.exists(old):
                os.remove(old)
            os.replace(LOG_FILE, old)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            s.update(json.load(f))
    except Exception:
        pass
    return s


def save_settings(s):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
    except Exception:
        log("save_settings failed: " + traceback.format_exc())


def detect_direction(text):
    """Есть кириллица -> RU->EN, иначе есть латиница -> EN->RU."""
    if CYR.search(text):
        return ("ru", "en")
    if LAT.search(text):
        return ("en", "ru")
    return None


# ---------------------------------------------------------------- переводчики

UA = "Mozilla/5.0"
UA_BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"


# Сначала IPv4: у многих (роутер, провайдер) IPv6 есть в DNS, но подключения по нему отклоняются.
_orig_getaddrinfo = socket.getaddrinfo


def _getaddrinfo_v4_first(*args, **kw):
    res = _orig_getaddrinfo(*args, **kw)
    return sorted(res, key=lambda r: 0 if r[0] == socket.AF_INET else 1)


socket.getaddrinfo = _getaddrinfo_v4_first

NET_TEST_HOSTS = ["translate.googleapis.com", "translate.yandex.net", "api.mymemory.translated.net",
                  "www.bing.com", "speller.yandex.net"]


def net_diagnostics(timeout=3):
    """Подробная проверка сети для журнала: какие адреса у сервисов и подключается ли к каждому."""
    lines = [f"сеть: прокси системы {urllib.request.getproxies() or 'нет'}"]
    for host in NET_TEST_HOSTS:
        try:
            addrs = []
            for fam, _, _, _, sa in _orig_getaddrinfo(host, 443, 0, socket.SOCK_STREAM):
                if sa[0] not in [a[1] for a in addrs]:
                    addrs.append(("IPv4" if fam == socket.AF_INET else "IPv6", sa[0], fam, sa))
        except Exception as e:
            lines.append(f"  {host}: DNS не нашёл адрес ({e})")
            continue
        for kind, ip, fam, sa in addrs[:4]:
            t = time.time()
            s = socket.socket(fam, socket.SOCK_STREAM)
            s.settimeout(timeout)
            try:
                s.connect(sa)
                res = "подключился"
            except Exception as e:
                res = f"ошибка: {e!r}"
            finally:
                s.close()
            lines.append(f"  {host} {kind} {ip}: {res} за {time.time() - t:.2f} с")
    for ln in lines:
        log(ln)
    return lines


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # без системного прокси
_NET = {"direct": False, "logged": False}


def _fresh_open(req, timeout=None):
    """Как urllib.request.urlopen, но настройки прокси Windows читаются заново при каждом запросе.
    (Обычный urlopen запоминает их при первом запросе: если тогда был включён прокси какой-то
    программы, а потом его выключили, программа так и стучится в несуществующий прокси.)"""
    return urllib.request.build_opener(urllib.request.ProxyHandler(urllib.request.getproxies())).open(
        req, timeout=timeout)


def _refused(e):
    r = getattr(e, "reason", e)
    return isinstance(r, ConnectionRefusedError) or getattr(r, "errno", None) in (111, 10061)


def _http(url, data=None, headers=None, timeout=4, method=None, opener=None):
    """Запрос в интернет. Если в системе указан прокси (его ставят VPN-программы), а он не отвечает
    («подключение отвергнуто») — пробуем напрямую и дальше ходим напрямую."""
    h = {"User-Agent": UA}
    h.update(headers or {})

    def go(open_fn):
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        with open_fn(req, timeout=timeout) as r:
            return r.read().decode("utf-8")
    if opener:
        return go(opener.open)
    first, second = (_DIRECT.open, _fresh_open) if _NET["direct"] else (_fresh_open, _DIRECT.open)
    try:
        return go(first)
    except (urllib.error.URLError, OSError) as e:
        proxies = urllib.request.getproxies()
        if not (_refused(e) or _NET["direct"]):
            raise
        if not _NET["logged"]:
            _NET["logged"] = True
            log(f"сеть: системный прокси {proxies} не отвечает — пробую напрямую")
        out = go(second)
        _NET["direct"] = second is _DIRECT.open
        return out


class MultiMethodService:
    """Сервис с несколькими способами доступа: пробуем по очереди, удачный запоминаем."""
    name = "?"

    def methods(self):
        return []

    def __init__(self):
        self._good = None
        self.last_report = []

    def translate(self, text, src, tgt, timeout=4):
        ms = self.methods()
        if self._good is not None:
            ms = [m for m in ms if m.__name__ == self._good] + [m for m in ms if m.__name__ != self._good]
        errors = []
        for m in ms:
            try:
                out = m(text, src, tgt, timeout)
                if out and out.strip():
                    if self._good != m.__name__:
                        log(f"{self.name}: работает способ {m.__name__}")
                    self._good = m.__name__
                    self.last_report = errors + [f"{m.__name__}: ok"]
                    return out
                errors.append(f"{m.__name__}: пустой ответ")
            except Exception as e:
                errors.append(f"{m.__name__}: {e}")
        self._good = None
        self.last_report = errors
        log(f"{self.name} все способы: {errors}")
        raise RuntimeError(errors[-1] if errors else "нет способов")


class GoogleService(MultiMethodService):
    name = "Google"

    def methods(self):
        return [self.gtx_api, self.dict_chrome, self.gtx_site]

    @staticmethod
    def _gtx(host, text, src, tgt, timeout):
        q = urllib.parse.urlencode({"client": "gtx", "sl": src, "tl": tgt, "dt": "t", "q": text})
        data = json.loads(_http(f"https://{host}/translate_a/single?" + q, timeout=timeout))
        return "".join(part[0] for part in data[0] if part and part[0])

    def gtx_api(self, text, src, tgt, timeout):
        return self._gtx("translate.googleapis.com", text, src, tgt, timeout)

    def gtx_site(self, text, src, tgt, timeout):
        return self._gtx("translate.google.com", text, src, tgt, timeout)

    def dict_chrome(self, text, src, tgt, timeout):
        q = urllib.parse.urlencode({"client": "dict-chrome-ex", "sl": src, "tl": tgt, "q": text})
        data = json.loads(_http("https://clients5.google.com/translate_a/t?" + q, timeout=timeout))
        first = data[0] if isinstance(data, list) else data
        if isinstance(first, list):
            first = first[0]
        if isinstance(data, dict):
            return "".join(s.get("trans", "") for s in data.get("sentences", []))
        return first


class MicrosoftService(MultiMethodService):
    """Переводчик Microsoft / Bing."""
    name = "Microsoft"

    def __init__(self):
        super().__init__()
        self._token = None
        self._token_time = 0
        self._bing = None      # (opener, ig, iid, key, token, time)

    def methods(self):
        return [self.bing_web, self.edge_api]

    def edge_api(self, text, src, tgt, timeout):
        if not self._token or time.time() - self._token_time > 480:
            self._token = _http("https://edge.microsoft.com/translate/auth", timeout=timeout,
                                headers={"User-Agent": UA_BROWSER + " Edg/130.0"}).strip()
            self._token_time = time.time()
        url = ("https://api-edge.cognitive.microsofttranslator.com/translate?"
               + urllib.parse.urlencode({"from": src, "to": tgt, "api-version": "3.0"}))
        try:
            raw = _http(url, data=json.dumps([{"Text": text}]).encode("utf-8"), timeout=timeout,
                        headers={"Authorization": "Bearer " + self._token, "Content-Type": "application/json"})
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                self._token = None
            raise
        return json.loads(raw)[0]["translations"][0]["text"]

    def _bing_session(self, timeout, force=False):
        if self._bing and not force and time.time() - self._bing[5] < 1800:
            return self._bing
        import http.cookiejar
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        html = _http("https://www.bing.com/translator", timeout=timeout + 3, opener=opener,
                     headers={"User-Agent": UA_BROWSER, "Accept-Language": "ru,en;q=0.8"})
        ig = re.search(r'IG:"([^"]+)"', html)
        iid = re.search(r'data-iid="([^"]+)"', html)
        helper = re.search(r"params_AbusePreventionHelper\s*=\s*\[([^\]]+)\]", html)
        if not (ig and helper):
            raise RuntimeError("Bing: не нашёл параметры страницы")
        parts = [p.strip().strip('"') for p in helper.group(1).split(",")]
        self._bing = (opener, ig.group(1), iid.group(1) if iid else "translator.5023", parts[0], parts[1], time.time())
        return self._bing

    def bing_web(self, text, src, tgt, timeout):
        for attempt in (0, 1):
            opener, ig, iid, key, token, _ = self._bing_session(timeout, force=attempt == 1)
            url = f"https://www.bing.com/ttranslatev3?isVertical=1&&IG={ig}&IID={iid}"
            body = urllib.parse.urlencode({"fromLang": src, "to": tgt, "text": text, "token": token,
                                           "key": key, "tryFetchingGenderDebiasedTranslations": "true"}).encode()
            raw = _http(url, data=body, timeout=timeout, opener=opener,
                        headers={"User-Agent": UA_BROWSER, "Content-Type": "application/x-www-form-urlencoded",
                                 "Referer": "https://www.bing.com/translator"})
            data = json.loads(raw) if raw.strip() else None
            if isinstance(data, list) and data and data[0].get("translations"):
                return data[0]["translations"][0]["text"]
        raise RuntimeError(f"Bing: неожиданный ответ {str(data)[:80]}")


class YandexService(MultiMethodService):
    """Яндекс Переводчик (неофициально, может перестать работать)."""
    name = "Яндекс"

    def __init__(self):
        super().__init__()
        import uuid
        self._ucid = uuid.uuid4().hex
        self._sid = None
        self._sid_time = 0

    def methods(self):
        return [self.android_api, self.widget_api]

    def android_api(self, text, src, tgt, timeout):
        url = ("https://translate.yandex.net/api/v1/tr.json/translate?"
               + urllib.parse.urlencode({"ucid": self._ucid, "srv": "android", "format": "text"}))
        raw = _http(url, data=urllib.parse.urlencode({"text": text, "lang": f"{src}-{tgt}"}).encode("utf-8"),
                    timeout=timeout, headers={"User-Agent": "ru.yandex.translate/24.10.1",
                                              "Content-Type": "application/x-www-form-urlencoded"})
        data = json.loads(raw)
        if data.get("code") == 200 and data.get("text"):
            return "".join(data["text"])
        raise RuntimeError(f"код {data.get('code')}")

    def widget_api(self, text, src, tgt, timeout):
        if not self._sid or time.time() - self._sid_time > 3000:
            js = _http("https://translate.yandex.net/website-widget/v1/widget.js"
                       "?widgetId=ytWidget&pageLang=ru&widgetTheme=light&autoMode=false", timeout=timeout)
            m = re.search(r"sid\s*:\s*'([0-9a-f.]+)'", js)
            if not m:
                raise RuntimeError("Яндекс не выдал ключ сессии")
            self._sid, self._sid_time = m.group(1), time.time()
        last = None
        for variant in (self._sid, ".".join(p[::-1] for p in self._sid.split("."))):
            url = ("https://translate.yandex.net/api/v1/tr.json/translate?"
                   + urllib.parse.urlencode({"id": variant + "-0-0", "srv": "tr-text",
                                             "lang": f"{src}-{tgt}", "reason": "auto", "format": "text"}))
            try:
                raw = _http(url, data=urllib.parse.urlencode({"text": text}).encode("utf-8"), timeout=timeout,
                            headers={"Content-Type": "application/x-www-form-urlencoded",
                                     "Referer": "https://translate.yandex.ru/"})
                data = json.loads(raw)
                if data.get("code") == 200 and data.get("text"):
                    return "".join(data["text"])
                last = RuntimeError(f"код {data.get('code')}")
            except Exception as e:
                last = e
        self._sid = None
        raise last


class MyMemoryService:
    name = "MyMemory"

    def translate(self, text, src, tgt, timeout=4):
        q = urllib.parse.urlencode({"q": text, "langpair": f"{src}|{tgt}"})
        data = json.loads(_http("https://api.mymemory.translated.net/get?" + q, timeout=timeout))
        out = data.get("responseData", {}).get("translatedText")
        if not out or data.get("responseStatus") not in (200, "200"):
            raise RuntimeError(f"MyMemory: {data.get('responseDetails') or data.get('responseStatus')}")
        return out


class OnlineTranslator:
    ORDER = ["google", "microsoft", "yandex", "mymemory"]

    def __init__(self):
        self.services = {
            "google": GoogleService(),
            "microsoft": MicrosoftService(),
            "yandex": YandexService(),
            "mymemory": MyMemoryService(),
        }
        self.preferred = "google"
        self.fallback = True   # если выбранный не ответил — пробовать остальные

    def _chain(self):
        chain = [self.preferred] + ([k for k in self.ORDER if k != self.preferred] if self.fallback else [])
        return [k for k in chain if k in self.services]

    def translate(self, text, src, tgt, timeout=4):
        """Возвращает (перевод, имя сервиса)."""
        errors = []
        for key in self._chain():
            svc = self.services[key]
            try:
                out = svc.translate(text, src, tgt, timeout=timeout)
                if out and out.strip():
                    return out.strip(), svc.name
                errors.append(f"{svc.name}: пустой ответ")
            except Exception as e:
                log(f"online {svc.name} failed: {e!r}")
                errors.append(f"{svc.name}: {e}")
        raise RuntimeError("Онлайн-сервисы не ответили (" + "; ".join(errors)[:200] + ")")

    def test_all(self, timeout=6):
        """Проверка всех сервисов: {key: (ok, текст/ошибка, секунды)}."""
        res = {}
        for key in self.ORDER:
            svc = self.services[key]
            t = time.time()
            try:
                out = svc.translate("Привет, нужен танк в подземелье", "ru", "en", timeout=timeout)
                res[key] = (True, out, time.time() - t)
            except Exception as e:
                rep = getattr(svc, "last_report", None)
                res[key] = (False, ("; ".join(rep) if rep else str(e))[:200], time.time() - t)
            log(f"test {svc.name}: {res[key]}")
        return res


def _model_open(req, timeout=12):
    try:
        return _fresh_open(req, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except OSError:
        if not urllib.request.getproxies():
            raise
        # A proxy can mutate the request before failing.
        return _DIRECT.open(urllib.request.Request(req.full_url, headers={k: v for k, v in req.headers.items() if k.lower() != "proxy-authorization"}),
                            timeout=timeout)


def _model_json(url):
    with _model_open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=8) as r:
        return json.load(r)


def _sha256(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _swap_model(src, dest, backup):
    if os.path.isdir(dest):
        os.rename(dest, backup)
    try:
        os.rename(src, dest)
    except Exception:
        if os.path.isdir(backup):
            os.rename(backup, dest)
        raise


def _version(value):
    return tuple(map(int, value.split(".")))


class OfflineModel:
    """Одна офлайн-модель для одного направления (например, ru->en)."""

    def __init__(self, src, tgt):
        self.src, self.tgt = src, tgt
        self.dir = os.path.join(DATA_DIR, f"model_{src}_{tgt}")
        self._translator = None
        self._sp = None
        self._lock = threading.Lock()

    @staticmethod
    def _find(root, name, want_dir=False):
        for dirpath, dirnames, filenames in os.walk(root):
            if want_dir and name in dirnames:
                return os.path.join(dirpath, name)
            if not want_dir and name in filenames:
                return os.path.join(dirpath, name)
        return None

    @classmethod
    def _complete(cls, root):
        model = cls._find(root, "model", want_dir=True)
        sp = cls._find(root, "sentencepiece.model")
        return bool(model and sp and os.path.getsize(sp) and all(
            os.path.isfile(os.path.join(model, name)) and os.path.getsize(os.path.join(model, name))
            for name in ("model.bin", "config.json", "shared_vocabulary.json")))

    def is_installed(self):
        return self._complete(self.dir)

    def _version_at(self, root):
        path = self._find(root, "metadata.json")
        if not path:
            raise ValueError("Нет описания модели Argos")
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
        if (meta["from_code"], meta["to_code"]) != (self.src, self.tgt):
            raise ValueError("Неверное направление перевода Argos")
        return _version(meta["package_version"])

    def _package(self):
        packages = _model_json(MODEL_INDEX_URL)
        return max((p for p in packages if p.get("from_code") == self.src
                    and p.get("to_code") == self.tgt), key=lambda p: _version(p["package_version"]))

    def candidate_urls(self, package):
        urls = [u for u in package.get("links", []) if u.startswith("https://")]
        if not urls and package["package_version"] == "1.9":
            urls.append(MODEL_FALLBACK_URLS[(self.src, self.tgt)])
        if not urls:
            raise RuntimeError("В каталоге Argos нет ссылки на модель")
        name = os.path.basename(urllib.parse.urlparse(urls[0]).path)
        return list(dict.fromkeys([f"https://data.argosopentech.com/argospm/v1/{name}", *urls]))

    def _fetch(self, url, dest, progress, label):
        """Качает с докачкой: обрывы и зависания не страшны."""
        total = 0
        stalls = 0
        while True:
            done = os.path.getsize(dest) if os.path.exists(dest) else 0
            if total and done >= total:
                return
            headers = {"User-Agent": "Mozilla/5.0"}
            headers["Range"] = f"bytes={done}-{done + 8 * 1024 * 1024 - 1}"
            try:
                req = urllib.request.Request(url, headers=headers)
                with _model_open(req, timeout=20) as r:
                    if r.status == 206:
                        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
                        if not match or int(match[1]) != done or not done <= int(match[2]) < int(match[3]):
                            raise OSError("Сервер прислал неверный диапазон")
                        end, total = int(match[2]) + 1, int(match[3])
                    else:
                        done = 0
                        open(dest, "wb").close()
                        end = total = int(r.headers.get("Content-Length") or 0)
                    with open(dest, "ab") as f:
                        got_any = False
                        while True:
                            chunk = r.read(1024 * 256)
                            if not chunk:
                                break
                            got_any = True
                            f.write(chunk)
                            done += len(chunk)
                            mb = done // 1048576
                            if total:
                                progress(int(done * 100 / total), f"{label}: {mb} из {total // 1048576} МБ")
                            else:
                                progress(-1, f"{label}: {mb} МБ")
                    if not got_any or (end and done != end):
                        raise OSError("Сервер прервал передачу файла")
                    stalls = 0
                    if not total or done >= total:
                        return
            except urllib.error.HTTPError as e:
                if e.code == 416 and done:
                    os.remove(dest)
                    total = 0
                    continue
                raise
            except Exception as e:
                stalls += 1
                log(f"download stall {stalls} at {done} bytes from {url}: {e!r}")
                if done == 0:
                    raise RuntimeError("сервер не отвечает")
                if stalls >= 3:
                    raise
                progress(-1, f"{label}: связь оборвалась, продолжаю… ({done // 1048576} МБ)")
                time.sleep(2)

    def install_from_file(self, path, expected=None):
        with tempfile.TemporaryDirectory(dir=DATA_DIR) as tmp:
            src = os.path.join(tmp, "new")
            with zipfile.ZipFile(path) as z:
                z.extractall(src)
            version = self._version_at(src)
            if not self._complete(src) or (expected and version != expected):
                raise RuntimeError("Неполная или неверная модель Argos")
            with self._lock:
                self._translator = self._sp = None
                _swap_model(src, self.dir, os.path.join(tmp, "old"))

    def download(self, progress=lambda pct, msg: None, label=""):
        progress(-1, f"{label} — проверяю версию…")
        installed = None
        if self.is_installed():
            try:
                installed = self._version_at(self.dir)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        try:
            package = self._package()
            version = _version(package["package_version"])
        except (OSError, ValueError, KeyError, TypeError) as e:
            log(f"Argos index: {e!r}")
            if installed:
                return None
            package, version = {"package_version": "1.9"}, (1, 9)
        if installed and installed >= version:
            return False
        tag = "_".join(map(str, version))
        tmp_zip = os.path.join(DATA_DIR, f"download_{self.src}_{self.tgt}_{tag}.zip")
        errors = []
        for url in self.candidate_urls(package):
            host = urllib.parse.urlparse(url).netloc
            progress(-1, f"{label} — подключаюсь к {host}…")
            try:
                self._fetch(url, tmp_zip, progress, label)
                try:
                    self.install_from_file(tmp_zip, version)
                finally:
                    if os.path.exists(tmp_zip):
                        os.remove(tmp_zip)
                return True
            except Exception as e:
                log(f"Argos {host}: {e!r}")
                errors.append(f"{host}: {e}")
        raise RuntimeError("\n".join(errors))

    def _load(self):
        if self._translator is not None:
            return
        import ctranslate2
        import sentencepiece
        model_path = self._find(self.dir, "model", want_dir=True)
        sp_path = self._find(self.dir, "sentencepiece.model")
        threads = max(1, min(4, (os.cpu_count() or 2)))
        self._translator = ctranslate2.Translator(model_path, device="cpu", inter_threads=1, intra_threads=threads)
        self._sp = sentencepiece.SentencePieceProcessor(model_file=sp_path)

    def warm_up(self):
        if self.is_installed():
            with self._lock:
                self._load()

    def loaded(self):
        return self._translator is not None

    def unload(self):
        with self._lock:
            self._translator = None
            self._sp = None

    def translate(self, text):
        if not self.is_installed():
            raise RuntimeError("Офлайн-модель не скачана. Нажми «Скачать офлайн-модели».")
        with self._lock:
            self._load()
            sentences = [s for s in re.split(r"(?<=[.!?…])\s+", text.strip()) if s]
            tokens = [self._sp.encode(s, out_type=str) for s in sentences]
            results = self._translator.translate_batch(tokens, beam_size=4, max_decoding_length=256)
            out = [self._sp.decode(r.hypotheses[0]) for r in results]
        return " ".join(o.replace("▁", " ").strip() for o in out)


# ---------------------------------------------------------------- логика

SLASH_CMD = re.compile(r"^(/\S+\s+)(.*)$", re.S)
WHISPER_CMD = re.compile(r"^(/(?:w|whisper|t|tell|ш)\s+\S+\s+)(.*)$", re.S | re.I)


# ---------------------------------------------------------------- Tencent HY-MT

HYMT_SIZE = 1348432160
HYMT_SHA = "bae6e591103654ff43ef0de7d1492f6e6df1f955505f6bb2cc52e86fc399a942"
HYMT_FILE = "Hy-MT3-1.8B-Q4_K_M.gguf"
HYMT_URLS = [
    f"https://huggingface.co/tencent/Hy-MT3-1.8B-GGUF/resolve/main/{HYMT_FILE}",
    f"https://hf-mirror.com/tencent/Hy-MT3-1.8B-GGUF/resolve/main/{HYMT_FILE}",
    f"https://modelscope.cn/models/Tencent-Hunyuan/Hy-MT3-1.8B-GGUF/resolve/master/{HYMT_FILE}",
]
LANG_NAMES = {"en": "English", "ru": "Russian"}


def _runtime_dir():
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "llama")


def _kill_on_close_job():
    """Windows Job Object: если программа закроется или упадёт, модель тоже выгрузится."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in
                        ("r", "w", "o", "rb", "wb", "ob")]

        class BASIC(ctypes.Structure):
            _fields_ = [("a", ctypes.c_longlong), ("b", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                        ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", wintypes.DWORD),
                        ("f", ctypes.c_size_t), ("g", wintypes.DWORD), ("h", wintypes.DWORD)]

        class EXT(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO_COUNTERS), ("p", ctypes.c_size_t),
                        ("j", ctypes.c_size_t), ("pp", ctypes.c_size_t), ("pj", ctypes.c_size_t)]

        job = k32.CreateJobObjectW(None, None)
        info = EXT()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        return job
    except Exception:
        return None


class HyMTModel:
    """Качественная офлайн-модель Tencent Hy-MT3 (1.8B), переводит в обе стороны."""

    def __init__(self):
        self.dir = os.path.join(DATA_DIR, "hymt")
        self.target = os.path.join(self.dir, HYMT_FILE)
        self.legacy = os.path.join(self.dir, "HY-MT1.5-1.8B-Q4_K_M.gguf")
        self.path = self.target if self.current() else self.legacy
        self.proc = None
        self.port = None
        self._lock = threading.Lock()
        self._job = None

    def is_installed(self):
        return os.path.isfile(self.path) and os.path.getsize(self.path) > 500 * 1048576

    def current(self):
        return os.path.isfile(self.target) and os.path.getsize(self.target) == HYMT_SIZE

    def _activate(self, tmp):
        if os.path.getsize(tmp) != HYMT_SIZE or _sha256(tmp) != HYMT_SHA:
            raise ValueError(f"Файл не прошёл проверку. Нужен {HYMT_FILE}")
        with self._lock:
            self.stop()
            if os.path.abspath(tmp) != os.path.abspath(self.target):
                os.replace(tmp, self.target)
            self.path = self.target

    def install_from_file(self, path, progress=lambda pct, msg: None):
        os.makedirs(self.dir, exist_ok=True)
        progress(-1, "Проверяю Hy-MT3…")
        if os.path.abspath(path) == os.path.abspath(self.target):
            self._activate(path)
            return
        with tempfile.TemporaryDirectory(dir=self.dir) as tmp:
            copy = os.path.join(tmp, HYMT_FILE)
            shutil.copyfile(path, copy)
            self._activate(copy)

    def download(self, progress=lambda pct, msg: None, label="Модель Hy-MT3"):
        os.makedirs(self.dir, exist_ok=True)
        progress(-1, "Проверяю Hy-MT3…")
        if self.current() and _sha256(self.target) == HYMT_SHA:
            return False
        tmp = self.target + ".part"
        errors = []
        for url in HYMT_URLS:
            host = urllib.parse.urlparse(url).netloc
            progress(-1, f"{label} — подключаюсь к {host}…")
            try:
                if not os.path.exists(tmp) or os.path.getsize(tmp) != HYMT_SIZE:
                    OfflineModel._fetch(None, url, tmp, progress, label)
                try:
                    self._activate(tmp)
                except ValueError:
                    os.remove(tmp)
                    raise
                return True
            except Exception as e:
                log(f"Hy-MT3 {host}: {e!r}")
                errors.append(f"{host}: {e}")
        raise RuntimeError("\n".join(errors))

    def _alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _health(self):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                return b"ok" in r.read()
        except Exception:
            return False

    def start(self):
        with self._lock:
            if self._alive() and self._health():
                return
            if not self.is_installed():
                raise RuntimeError("Качественная модель не скачана.")
            self.stop()
            import socket
            import subprocess
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
            s.close()
            exe = os.path.join(_runtime_dir(), "llama-server.exe")
            threads = max(2, (os.cpu_count() or 4) // 2)
            args = [exe, "-m", self.path, "--host", "127.0.0.1", "--port", str(self.port),
                    "-c", "2048", "-t", str(threads), "-ngl", "0", "--parallel", "1"]
            flags = 0x08000000 | 0x00004000  # без окна, пониженный приоритет — игра не тормозит
            logf = open(os.path.join(DATA_DIR, "hymt_server.log"), "w", encoding="utf-8", errors="replace")
            self.proc = subprocess.Popen(args, cwd=_runtime_dir(), stdout=logf, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, creationflags=flags)
            try:
                if self._job is None:
                    self._job = _kill_on_close_job()
                if self._job:
                    import ctypes
                    h = ctypes.windll.kernel32.OpenProcess(0x1F0FFF, False, self.proc.pid)
                    ctypes.windll.kernel32.AssignProcessToJobObject(self._job, h)
            except Exception:
                pass
            deadline = time.time() + 120
            while time.time() < deadline:
                if not self._alive():
                    raise RuntimeError("Модель не запустилась (подробности в hymt_server.log).")
                if self._health():
                    return
                time.sleep(0.5)
            self.stop()
            raise RuntimeError("Модель слишком долго загружается.")

    def stop(self):
        p = self.proc
        self.proc = None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def warm_up(self):
        if self.is_installed():
            self.start()

    def loaded(self):
        return self._alive()

    def unload(self):
        self.stop()

    def translate(self, text, src, tgt):
        self.start()
        prompt = (f"Translate the following segment into {LANG_NAMES[tgt]}, "
                  f"without additional explanation.\n\n{text}")
        if self.path == self.target and any(is_protected(w) for w in WORD_RE.findall(text)):
            prompt = (f"Translate the following segment into {LANG_NAMES[tgt]}, without additional explanation. "
                      f"Context: multiplayer game chat.\n\n{text}")
        body = json.dumps({
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0 if self.path == self.target else 0.7, "top_k": 20, "top_p": 0.6, "repeat_penalty": 1.05,
            "max_tokens": 300, "stream": False,
        }).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read().decode("utf-8"))
        out = data["choices"][0]["message"]["content"].strip()
        return out.strip('"').strip()


# ---------------------------------------------------------------- словарь игровых слов

DEFAULT_GLOSSARY = """# Словарь игровых слов. Каждая строка: русское = english
# Варианты через «/». Эти слова корректор не трогает, а переводчик переводит именно так.
# «рус -> english» — только с русского на английский (для слов вроде need, go, drop,
# которые в обычном английском тексте переводить по-игровому не нужно).
# Строки с # — комментарии. Можно удалять ненужное и добавлять своё.

# ===== World of Warcraft =====
хил/хила/хилу/хилом/хилы/хилов = healer/heal/heals
танк/танка/танку/танком/танки = tank
дд/дамагер/дамагера/дамагеры = dps/dd
рдд = ranged dps
мдд = melee dps
кд = cooldown
рейд/рейда/рейде/рейдом = raid
данж/данжа/данже/данжи/подземелье = dungeon
пати/пачка/пачку = group
инвайт/инвайтни/инвай = invite
бафф/баф/бафни = buff
агр/агро = aggro
вайп/вайпнулись = wipe
мана/маны = mana
ВЦ = Wailing Caverns/WC
ДМ/Мёртвые копи = Deadmines/DM
СФК = Shadowfang Keep/SFK
БФД = Blackfathom Deeps/BFD
# Классы
воин/воина/воины = warrior/war
маг/мага/магу/маги/магов = mage
жрец/прист/приста/присты = priest
разбойник/рога/роги/рогу = rogue
друид/друля/дру = druid/dru
шаман/шам/шама/шамы = shaman/sham
паладин/паладина/паладины/паладином = paladin/pally
охотник/хант/ханта/ханты = hunter
чернокнижник/варлок/варлока/варлоки = warlock/lock
рыцарь смерти/дк = death knight/DK
# Подземелья и рейды
Огненная пропасть = Ragefire Chasm/RFC
Тюрьма/Стоки = Stockade/Stocks
Гномреган/Гномер = Gnomeregan/Gnomer
РФК/Лабиринты Иглошкурых = Razorfen Kraul/RFK
РФД/Курганы Иглошкурых = Razorfen Downs/RFD
Монастырь/СМ = Scarlet Monastery/SM
Кладбище = Graveyard/GY
Библиотека/Библа = Library/Lib
Оружейная = Armory/Arm
Собор = Cathedral/Cath
Ульдаман/Ульда = Uldaman/Ulda
ЗФ/Зул'Фаррак = Zul'Farrak/ZF
Мародон/Мара = Maraudon/Mara
Затонувший храм/Храм = Sunken Temple/ST
БРД/Глубины Чёрной горы = Blackrock Depths/BRD
ЛБРС/Нижний пик = LBRS
УБРС/Верхний пик = UBRS
Стратхольм/Страт = Stratholme/Strat
Некроситет/Шоло = Scholomance/Scholo
Забытый город/Диремаул = Dire Maul
МК/Огненные недра = Molten Core/MC
Ониксия/Оня/Ониксии = Onyxia/Ony
БВЛ/Логово Крыла Тьмы = Blackwing Lair/BWL
ЗГ/Зул'Гуруб = Zul'Gurub/ZG
АК20 = AQ20
АК40 = AQ40
Наксрамас/Накс = Naxxramas/Naxx
ЦЛК/Цитадель Ледяной Короны = ICC
Испытание крестоносца = ToC
Ульдуар = Ulduar/Uld
# Группа и бой
лфг = LFG
лфм = LFM
ищу/ищем = LF
ищем ещё одного = LF1M
ищем ещё двоих = LF2M
ищем ещё троих = LF3M
кик/кикни/кикнуть -> kick
моб/мобы/мобов/мобом = mob/mobs
пулл/пулить/пульни = pull
сплит -> split
лут/лутать/лутаю = loot
дроп/дропнулся/дропнулось -> drop
нид/нидаю -> need
грид/гридаю -> greed
ролл/роллить/ролю -> roll
мастер лут/мл = master loot/ML
ресни/реснуть/ресать -> res
соулстоун/камень души = soulstone/SS
призыв/суммон/саммон/суммонить = summon
камень встречи = meeting stone
портал/порталы/порт -> portal
хс/камень возвращения = hearthstone/HS
кайт/кайтить = kite
застанил/застанить/застань -> stun
сапни/сапнуть -> sap
овца/овцу/овечка/шип -> sheep
шеклы -> shackle
трап/ловушка -> trap
сайленс/молчанка -> silence
дисп/диспел/диспельни/диспелить = dispel
сбить каст/сбей каст -> interrupt
контроль -> CC
АОЕ/аое/аоешка = AoE
рдд = ranged dps
мдд = melee dps
кд = cooldown
бос/босс/боса/босса = boss
трэш/треш = trash
ласт = last
питомец/питомца/петы = pet
тотем/тотемы = totem
маунт/маунта = mount
# Персонаж и предметы
лвл/лвла = lvl/level
квест/квеста/квесты/квестов = quest
спек/спека/спеки = spec
шмот/шмотки/шмота = gear
голд/голда/голды = gold/g
репа/репутация = rep/reputation
крафт/крафтить = craft
аук/аукцион/аукциона = AH/auction house
гильдия/ги/гильда/гильду = guild
гильдмастер = GM
офицер = officer
# Чат
куплю = WTB
продам = WTS
обменяю = WTT
спасибо/спс/пасиб = ty/thx
пожалуйста/плиз/пж = pls/please
поздравляю/грац = gz/grats
отошёл/афк = afk
сейчас вернусь = brb
не за что = np
гг = gg
хорошо сыграли/вп = wp
гл = gl
веселитесь/хф = hf
хз -> idk
го/погнали -> go
рч/проверка готовности = ready check/rc

# ===== Overwatch: герои (официальные русские имена и прозвища) =====
# Танки
D.Va/Дива/Дива = D.Va/Dva
Кулак Смерти/Кулак/Думфист = Doomfist
Королева Стервятников/Королева/Квин = Junker Queen
Мауга = Mauga
Ориса = Orisa
Раматтра/Рама = Ramattra
Райнхардт/Рейнхардт/Рейн/Райн = Reinhardt/Rein
Турбосвин/Свин/Турбик = Roadhog/Hog
Сигма = Sigma
Уинстон/Винстон = Winston
Таран/Хомяк/Хомячок = Wrecking Ball/Ball/Hammond
Заря = Zarya
Азарт = Hazard
Домина = Domina
# Урон
Эш = Ashe
Бастион = Bastion
Кэссиди/Кэсс/Маккри = Cassidy/Cass
Эхо = Echo
Гэндзи/Генджи/Гендзи = Genji
Хандзо/Ханзо = Hanzo
Крысавчик/Крыса = Junkrat
Мэй/Мей = Mei
Фарра = Pharah
Жнец/Рипер = Reaper
Соджорн/Соджорна = Sojourn
Солдат-76/Солдат/Солдат 76 = Soldier: 76/Soldier/S76
Сомбра = Sombra
Симметра/Сима = Symmetra/Sym
Торбьорн/Торб = Torbjörn/Torbjorn/Torb
Трейсер = Tracer
Венчура = Venture
Роковая вдова/Вдова = Widowmaker/Widow
Фрейя = Freja
Вендетта = Vendetta
Ань Жань/Анран = Anran
Эмре = Emre
Сьерра = Sierra
# Поддержка
Ана = Ana
Батист/Бап = Baptiste/Bap
Бригитта/Бриг/Бригитте = Brigitte/Brig
Иллари = Illari
Джуно = Juno
Кирико = Kiriko
Ткач жизни/Ткач = Lifeweaver/Weaver
Лусио/Лусьо = Lúcio/Lucio
Ангел/Мерси = Mercy
Мойра = Moira
Дзенъятта/Дзен/Зеня = Zenyatta/Zen
У Ян/Уян = Wuyang
Мизуки = Mizuki
Фика/Кошка с ранцем/Котик = Jetpack Cat/Fika

# ===== Overwatch: термины =====
ульта/ульту/ульты/ульт = ult/ultimate
саппорт/сапорт/саппорты/хилка = support
фланг/фланге = flank
пуш/пушим/пушить = push
фокус/фокусим = focus
"""

_GLOSSARY = {"ru2en": [], "en2ru": [], "protect": set(), "stems": set()}
_RU_VOWELS = "аяоеёуюыиьй"


def _ru_stem(word):
    """Основа русского слова для поиска с окончаниями: «вдова» → «вдов», «Уян» → «уян»."""
    w = word.lower()
    if " " in w or not CYR.fullmatch(w[:1] or " ") or len(w) < 3:
        return None
    s = w.rstrip(_RU_VOWELS)
    return s if len(s) >= 3 else None


def _pattern(term, src):
    stem = _ru_stem(term) if src == "ru" else None
    if stem:
        # основа + до 3 букв окончания: «вдову», «Уяна», «пушит»
        return r"(?<![\w])" + re.escape(stem) + r"[а-яё]{0,3}(?![\w])"
    return r"(?<![\w])" + re.escape(term) + r"(?![\w])"


def set_glossary(text):
    """Разобрать словарь «рус = eng»; варианты через «/»."""
    ru2en, en2ru, protect, stems = [], [], set(), set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        one_way = "->" in line
        if one_way:
            ru, en = [x.strip() for x in line.split("->", 1)]
        elif "=" in line:
            ru, en = [x.strip() for x in line.split("=", 1)]
        else:
            continue
        ru_forms = [f.strip() for f in ru.split("/") if f.strip()]
        en_forms = [f.strip() for f in en.split("/") if f.strip()]
        if not ru_forms or not en_forms:
            continue
        for f in ru_forms:
            ru2en.append((re.compile(_pattern(f, "ru"), re.IGNORECASE), en_forms[0], len(f)))
            st = _ru_stem(f)
            if st:
                stems.add(st)
        for f in ([] if one_way else en_forms):
            en2ru.append((re.compile(_pattern(f, "en"), re.IGNORECASE), ru_forms[0], len(f)))
        for f in ru_forms + en_forms:
            parts = f.split()
            for w in parts:
                # из фраз («Кошка с ранцем») короткие слова вроде «с», «в» не защищаем
                if len(parts) == 1 or len(w) >= 4:
                    protect.add(w.lower())
    ru2en.sort(key=lambda x: -x[2])   # длинные фразы — первыми
    en2ru.sort(key=lambda x: -x[2])
    _GLOSSARY.update(ru2en=ru2en, en2ru=en2ru, protect=protect, stems=stems)


def glossary_missing(user_text):
    """Строки стандартного словаря, которых нет в словаре пользователя (по русской части)."""
    def key(line):
        line = line.strip()
        if not line or line.startswith("#"):
            return None
        sep = "->" if "->" in line else "=" if "=" in line else None
        return line.split(sep, 1)[0].strip().lower() if sep else None
    have = {key(l) for l in (user_text or "").splitlines()} - {None}
    return [l for l in DEFAULT_GLOSSARY.splitlines() if key(l) and key(l) not in have]


def is_protected(word):
    w = word.lower()
    if w in _GLOSSARY["protect"]:
        return True
    return any(w.startswith(s) and len(w) - len(s) <= 3 and CYR.search(w) for s in _GLOSSARY["stems"])


def apply_glossary(text, src, tgt):
    """Заменить словарные слова на перевод до отправки переводчику."""
    pairs = _GLOSSARY["ru2en"] if (src, tgt) == ("ru", "en") else _GLOSSARY["en2ru"]
    for rx, rep, _ in pairs:
        text = rx.sub(rep, text)
    return text


set_glossary(DEFAULT_GLOSSARY)


# ---------------------------------------------------------------- словари для умного ручного CapsLock

from layouts import convert_text  # noqa: E402


def fix_mojibake(text):
    """Некоторые игры кладут в буфер русский текст в неправильной кодировке: «Ïðèâåò» или «ÐŸÑ€Ð¸Ð²ÐµÑ‚»
    вместо «Привет». Если похоже на это — возвращаем нормальный текст."""
    if not text or CYR.search(text) or not re.search("[\u00c0-\u00ff]", text):
        return text
    for enc in ("cp1252", "latin-1"):
        try:
            raw = text.encode(enc)
        except UnicodeEncodeError:
            continue
        for dec in ("utf-8", "cp1251"):
            try:
                fixed = raw.decode(dec)
            except UnicodeDecodeError:
                continue
            letters = [ch for ch in fixed if ch.isalpha()]
            cyr = sum(1 for ch in letters if CYR.match(ch))
            if letters and cyr / len(letters) >= 0.6:   # «café» не трогаем
                return fixed
    return text


class AutoLayout:
    """Распознаёт правильные слова и границу фразы для ручного исправления раскладки."""
    RU, EN = set("абвгдеёжзийклмнопрстуфхцчшщъыьэюя"), set("abcdefghijklmnopqrstuvwxyz")
    MIN_FREQ = {"ru": 5, "en": 300}
    MIN_BIGRAM = {"ru": 3, "en": 25}

    # английские сокращения, которые совпадают с русскими словами в другой раскладке
    SLANG = {"ofc", "tbh", "imo", "imho", "btw", "omg", "lmao", "rofl", "idk", "irl", "afaik", "smh", "ngl",
             # короткие английские сокращения и буквы, которые не стоит превращать в русские
             "vs", "fr", "fl", "lt", "nb", "cb", "ct", "vt", "t", "e"}

    def __init__(self):
        self.d, self.bi, self.skip = {}, {}, set()
        self._loading = False

    def load_async(self):
        if self.ready() or self._loading:
            return
        self._loading = True

        def work():
            try:
                self.load()
            except Exception:
                log("auto layout: " + traceback.format_exc())
            self._loading = False
        threading.Thread(target=work, daemon=True).start()

    def load(self):
        from spellchecker import SpellChecker
        for lang in ("ru", "en"):
            if lang in self.d:
                continue
            words = SpellChecker(language=lang, distance=1).word_frequency.dictionary
            c = Counter()
            if lang == "ru":   # сочетания букв нужны только для русского
                for w in words:
                    for i in range(len(w) - 1):
                        c[w[i:i + 2]] += 1
            self.bi[lang] = c
            self.d[lang] = words
        return self

    def ready(self):
        return "ru" in self.d and "en" in self.d

    def _core(self, s):
        return re.sub(r"^\W+|\W+$", "", s).lower()

    def _frequency(self, w, lang):
        if lang == "ru":
            w2 = w.replace("ё", "е")
            return max(self.d["ru"].get(w, 0), self.d["ru"].get(w2, 0), self.d["ru"].get(w2.replace("е", "ё"), 0))
        return self.d["en"].get(w, 0)

    def _known(self, w, lang, freq=0):
        return self._frequency(w, lang) > freq

    def _prefer_short_ru(self, text, c, a, lang):
        """Редкое английское совпадение не должно блокировать частое русское слово: tot → еще.
        Сравнение частот используем только для коротких слов и с большим запасом:
        частоты двух словарей собраны по разным корпусам, это не вероятности."""
        if lang != "en" or not 3 <= len(c) <= 4 or text.strip().isupper():
            return False
        if len(a) != len(c) or not set(a) <= self.RU or c in self.skip or c in self.SLANG:
            return False
        fc, fa = self._frequency(c, "en"), self._frequency(a, "ru")
        return fc < 1000 and fa >= 10000 and fa >= 50 * fc

    def _plausible(self, w, lang):
        c = self.bi[lang]
        return all(c.get(w[i:i + 2], 0) >= self.MIN_BIGRAM[lang] for i in range(len(w) - 1))

    def word_ok(self, text, lang):
        """Слово уже правильное в раскладке lang? (настоящее слово этого языка или из словаря игровых слов)"""
        c = self._core(text)
        if not c or any(ch.isdigit() for ch in c):
            return False
        if not set(c) <= (self.RU if lang == "ru" else self.EN):
            return False
        other = "en" if lang == "ru" else "ru"
        alt = self._core(convert_text(text, lang)[0])
        if len(c) <= 2 and alt and len(alt) == len(c) and set(alt) <= (self.RU if other == "ru" else self.EN) \
                and c not in self.skip and c not in self.SLANG \
                and self._decide_short(text, c, alt, lang, other, is_protected):
            return False   # «lf» — это «да», набранное не в той раскладке, хоть «LF» и есть в игровом словаре
        if is_protected(c) or c in self.SLANG:
            return True
        if not is_protected(alt) and self._prefer_short_ru(text, c, alt, lang):
            return False
        if len(c) <= 2:
            # короткие слова часто совпадают случайно: считаем правильными только очень частые,
            # и только если в другой раскладке это не такое же частое слово
            return self._known(c, lang, 5000 if lang == "en" else 300) and not self._known(alt, other, 300)
        return self._known(c, lang)

    def phrase_start(self, words, lang):
        """Фраза, набранная подряд (список слов, как они выглядят сейчас): с какого слова исправлять.
        Последнее слово исправляем всегда; идём назад и останавливаемся на первом правильном слове —
        так «hello ghbdtn» станет «hello привет», а не «руддщ привет»."""
        if not self.ready() or not words:
            return 0
        i = len(words) - 1
        while i > 0 and not self.word_ok(words[i - 1], lang):
            i -= 1
        return i

    RU_ONE = set("вскяиауо")   # русские слова из одной буквы

    def _decide_short(self, cur_text, c, a, cur, other, protected):
        """Слова из 1–2 букв: «lf» → «да», «yt» → «не», «z» → «я». Короткие сочетания часто совпадают
        случайно, поэтому исправляем, только если в другой раскладке получается очень частое слово,
        а набранное — не обычное слово своего языка."""
        f = lambda w, lang: self.d[lang].get(w, 0)
        if cur == "en":
            fc, fa = f(c, "en"), f(a, "ru")
            # русское слово должно быть заметно частым и встречаться намного чаще набранного английского:
            # «ye» → «ну», «xt» → «че»; а it, on, ok, no остаются (по-русски там бессмыслица)
            one = a in self.RU_ONE and fc < 1000
            if not (one or (fa >= 500 and fa >= 10 * fc)):
                return False
        else:
            if f(c, "ru") >= 1000 or c in self.RU_ONE:
                return False
            if f(a, "en") < 1000000:               # is, it, to, in … — только самые частые
                return False
        if protected(c) or protected(a):
            # слово из словаря игровых слов («lf» = LF): написанное большими буквами не трогаем,
            # а маленькими исправляем, только если в другой раскладке это очень частое слово («да»)
            if cur_text.strip().isupper() or max(f(a, other), 0) < 100000:
                return False
        return True

    def decide(self, cur_text, alt_text, cur, protected=None):
        """Вернуть True, если cur_text — ошибка раскладки, а alt_text — нужное слово."""
        if not self.ready():
            return False
        other = "en" if cur == "ru" else "ru"
        a, c = self._core(alt_text), self._core(cur_text)
        protected = protected or is_protected
        if not a or not c or len(a) != len(c) or c in self.skip or c in self.SLANG:
            return False
        if not set(a) <= (self.RU if other == "ru" else self.EN):
            return False
        if any(ch.isdigit() for ch in cur_text):
            return False
        if len(c) <= 2:
            return self._decide_short(cur_text, c, a, cur, other, protected)
        if protected(c) or protected(a):
            return False
        if self._prefer_short_ru(cur_text, c, a, cur):
            return True
        if set(c) <= (self.RU if cur == "ru" else self.EN):
            # английский словарь большой — хватает его; русский маленький, поэтому
            # ещё проверяем, похоже ли слово на русское по сочетаниям букв
            if self._known(c, cur) or (cur == "ru" and self._plausible(c, cur)):
                return False
        if any(ch.isdigit() for ch in cur_text):
            return False
        return self._known(a, other, self.MIN_FREQ[other])

# ---------------------------------------------------------------- проверка ошибок

class SpellChecker:
    """Исправление опечаток: Яндекс.Спеллер (основной), LanguageTool (запасной). Нужен интернет."""

    def _yandex(self, text, timeout):
        body = urllib.parse.urlencode({"text": text, "lang": "ru,en", "options": 2 | 4 | 512}).encode("utf-8")
        raw = _http("https://speller.yandex.net/services/spellservice.json/checkText", data=body,
                    timeout=timeout, headers={"Content-Type": "application/x-www-form-urlencoded"})
        fixes = [(e["pos"], e["len"], e["s"][0]) for e in json.loads(raw) if e.get("s")]
        return fixes

    PUNCT_CATEGORIES = {"PUNCTUATION", "TYPOGRAPHY"}

    def _languagetool(self, text, timeout, spelling=True, punctuation=False):
        lang = "ru-RU" if CYR.search(text) else "en-US"
        body = urllib.parse.urlencode({"text": text, "language": lang, "level": "default"}).encode("utf-8")
        raw = _http("https://api.languagetool.org/v2/check", data=body, timeout=timeout + 2,
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
        fixes = []
        for m in json.loads(raw).get("matches", []):
            rule = m.get("rule", {})
            kind = (rule.get("issueType") or "").lower()
            cat = (rule.get("category", {}).get("id") or "").upper()
            reps = m.get("replacements") or []
            if not reps:
                continue
            # только знаки препинания и пробелы; заглавные буквы и стиль не трогаем
            is_punct = cat in self.PUNCT_CATEGORIES or "COMMA" in (rule.get("id") or "")
            if cat == "CASING":
                continue
            if (punctuation and is_punct) or (spelling and not is_punct and kind in ("misspelling", "grammar")):
                fixes.append((m["offset"], m["length"], reps[0]["value"]))
        return fixes

    @staticmethod
    def _apply(text, fixes):
        out, n, last = text, 0, None
        fixes = [f for f in fixes if not is_protected(text[f[0]:f[0] + f[1]].strip())]
        for pos, length, rep in sorted(fixes, key=lambda f: f[0], reverse=True):
            if last is not None and pos + length > last:
                continue  # пересекающиеся правки пропускаем
            if out[pos:pos + length] != rep:
                out = out[:pos] + rep + out[pos + length:]
                n += 1
            last = pos
        return out, n

    def check(self, text, timeout=4, punctuation=False):
        """Возвращает (исправленный текст, сколько исправлений, сервис).
        punctuation=True — после орфографии ещё и знаки препинания (LanguageTool)."""
        errors = []
        fixed, n, name = None, 0, ""
        try:
            fixed, n = self._apply(text, self._yandex(text, timeout))
            name = "Яндекс.Спеллер"
        except Exception as e:
            log(f"spell Яндекс.Спеллер failed: {e!r}")
            errors.append(f"Яндекс.Спеллер: {e}")
        if fixed is None or punctuation:
            src = text if fixed is None else fixed
            try:
                fx = self._languagetool(src, timeout, spelling=fixed is None, punctuation=punctuation)
                fixed, n2 = self._apply(src, fx)
                n += n2
                name = "LanguageTool" if not name else name + " + LanguageTool"
            except Exception as e:
                log(f"spell LanguageTool failed: {e!r}")
                errors.append(f"LanguageTool: {e}")
                if fixed is None:
                    fixed = None
        if fixed is None:
            raise RuntimeError("Проверка ошибок недоступна (" + "; ".join(errors)[:160] + ")")
        return fixed, n, name


# ---------------------------------------------------------------- офлайн-проверка ошибок

SAGE_RELEASE = "https://api.github.com/repos/Chame1eon90/capslocker/releases/tags/models"
SAGE_ORIGINAL = "b2044efb2ef15feb327867fbf6ec90bffa54ffe8f118b711f0ec10146cc09b79"
SAGE_URL = "https://github.com/Chame1eon90/capslocker/releases/download/models/sage-ru-ct2-int8.zip"
WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё]+(?:[-'][A-Za-zА-Яа-яЁё]+)*")


def _match_case(src, word):
    if src.isupper() and len(src) > 1:
        return word.upper()
    if src[:1].isupper():
        return word[:1].upper() + word[1:]
    return word.lower() if src.islower() else word


class OfflineSpeller:
    """Без интернета: русский — модель SAGE (Сбер, по желанию скачивается),
    без неё и для английского — словари pyspellchecker (встроены)."""

    def __init__(self):
        self.dir = os.path.join(DATA_DIR, "sage_ru")
        self._lock = threading.Lock()
        self._tr = None
        self._tok = None
        self._prefix = ""
        self._dicts = {}

    # ---- модель SAGE
    @staticmethod
    def _complete(root):
        return all(os.path.isfile(os.path.join(root, f)) and os.path.getsize(os.path.join(root, f))
                   for f in ("model.bin", "tokenizer.json", "config.json", "shared_vocabulary.json"))

    def sage_installed(self):
        return self._complete(self.dir)

    def install_from_file(self, path, digest=None):
        with tempfile.TemporaryDirectory(dir=DATA_DIR) as tmp:
            with zipfile.ZipFile(path) as z:
                z.extractall(os.path.join(tmp, "new"))
            src = next((root for root, _, _ in os.walk(tmp) if self._complete(root)), None)
            if not src:
                raise RuntimeError("Неполная модель SAGE")
            with open(os.path.join(src, ".archive-sha256"), "w", encoding="ascii") as f:
                f.write(digest or _sha256(path))
            with self._lock:
                self._tr = self._tok = None
                _swap_model(src, self.dir, os.path.join(tmp, "old"))

    def download(self, progress=lambda pct, msg: None, label="Модель SAGE"):
        progress(-1, "Проверяю версию SAGE…")
        try:
            asset = next(a for a in _model_json(SAGE_RELEASE)["assets"]
                         if a["name"] == "sage-ru-ct2-int8.zip")
            digest = (asset.get("digest") or "").removeprefix("sha256:")
            if not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Нет контрольной суммы SAGE")
        except (OSError, ValueError, KeyError, TypeError, StopIteration) as e:
            log(f"SAGE release: {e!r}")
            if self.sage_installed():
                return None
            digest = SAGE_ORIGINAL
        if self.sage_installed():
            try:
                with open(os.path.join(self.dir, ".archive-sha256"), encoding="ascii") as f:
                    if f.read().strip() == digest:
                        return False
            except FileNotFoundError:
                # Сборки до 47 не записывали хеш архива.
                if digest == SAGE_ORIGINAL and _sha256(os.path.join(self.dir, "model.bin")) == (
                        "dfdeb22e86a9de074c4c763aed85ac37244f36f655e2b0d78716d5fa7d13ebe8"):
                    return False
        tmp = os.path.join(DATA_DIR, f"download_sage_{digest}.zip")
        OfflineModel._fetch(None, SAGE_URL, tmp, progress, label)
        try:
            if _sha256(tmp) != digest:
                raise ValueError("Архив SAGE не прошёл проверку")
            self.install_from_file(tmp, digest)
            return True
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def loaded(self):
        return self._tr is not None or bool(self._dicts)

    def unload(self):
        with self._lock:
            self._tr = None
            self._tok = None
            self._dicts = {}

    def _load_sage(self):
        if self._tr is not None:
            return
        import ctranslate2
        import tokenizers
        try:
            cfg = json.load(open(os.path.join(self.dir, "sage_config.json"), encoding="utf-8"))
            self._prefix = cfg.get("prefix", "")
        except Exception:
            self._prefix = ""
        threads = max(1, min(4, (os.cpu_count() or 2)))
        self._tr = ctranslate2.Translator(self.dir, device="cpu", compute_type="int8", intra_threads=threads)
        self._tok = tokenizers.Tokenizer.from_file(os.path.join(self.dir, "tokenizer.json"))

    def _sage(self, text):
        toks = self._tok.encode(self._prefix + text).tokens
        res = self._tr.translate_batch([toks], beam_size=1, max_decoding_length=int(len(toks) * 1.5) + 8)
        ids = [self._tok.token_to_id(t) for t in res[0].hypotheses[0]]
        return self._tok.decode([i for i in ids if i is not None], skip_special_tokens=True).strip()

    # ---- словари
    def _dict(self, lang):
        if lang not in self._dicts:
            from spellchecker import SpellChecker as _SC
            self._dicts[lang] = _SC(language=lang, distance=2)
        return self._dicts[lang]

    def _dict_fix(self, text):
        out, n, pos = [], 0, 0
        for m in WORD_RE.finditer(text):
            w = m.group(0)
            lang = "ru" if CYR.search(w) else "en"
            sc = self._dict(lang)
            fixed = w
            if len(w) > 2 and not is_protected(w) and not sc.known([w.lower()]):
                cand = sc.correction(w.lower())
                if cand and cand != w.lower():
                    fixed = _match_case(w, cand)
            out.append(text[pos:m.start()])
            out.append(fixed)
            n += fixed != w
            pos = m.end()
        out.append(text[pos:])
        return "".join(out), n

    @staticmethod
    def _merge(orig, model_out, punctuation):
        """Берём из ответа модели исправленные слова (и знаки — если нужна пунктуация),
        но регистр букв оставляем как у пользователя."""
        import difflib
        a = re.findall(r"\w+|[^\w\s]+|\s+", orig)
        b = re.findall(r"\w+|[^\w\s]+|\s+", model_out)
        norm = lambda t: t.lower() if t.strip() else " "
        sm = difflib.SequenceMatcher(a=[norm(t) for t in a], b=[norm(t) for t in b], autojunk=False)
        res, n = [], 0
        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op == "equal":
                res.extend(a[i1:i2])
                continue
            seg_a, seg_b = a[i1:i2], b[j1:j2]
            words_a = [t for t in seg_a if re.match(r"\w", t)]
            words_b = [t for t in seg_b if re.match(r"\w", t)]
            if punctuation:
                fixed = []
                wi = 0
                for t in seg_b:
                    if re.match(r"\w", t):
                        src = words_a[wi] if wi < len(words_a) else t
                        if len(words_a) == len(words_b) and is_protected(src):
                            fixed.append(src)
                        else:
                            fixed.append(_match_case(src, t) if len(words_a) == len(words_b) else t)
                        wi += 1
                    else:
                        fixed.append(t)
                res.extend(fixed)
                n += 1
            elif len(words_a) == len(words_b) and words_a:
                # только слова: знаки и пробелы оставляем как были
                wi = 0
                for t in seg_a:
                    if re.match(r"\w", t):
                        res.append(t if is_protected(t) else _match_case(t, words_b[wi]))
                        wi += 1
                    else:
                        res.append(t)
                n += sum(1 for x, y in zip(words_a, words_b) if x.lower() != y.lower())
            else:
                res.extend(seg_a)
        return "".join(res), n

    def check(self, text, punctuation=False):
        with self._lock:
            if CYR.search(text) and self.sage_installed():
                self._load_sage()
                out = self._sage(text)
                fixed, n = self._merge(text, out, punctuation)
                # точку в конце фразы не добавляем — в чатах её обычно не ставят
                if fixed.endswith(".") and not text.rstrip().endswith((".", "!", "?", "…")):
                    fixed = fixed[:-1]
                # английские слова внутри русской фразы — словарём
                if re.search(r"[A-Za-z]", fixed):
                    fixed, n2 = self._dict_fix(fixed)
                    n += n2
                return fixed, n, "офлайн SAGE"
            fixed, n = self._dict_fix(text)
            return fixed, n, "офлайн словарь"


class Engine:
    def __init__(self):
        self.online = OnlineTranslator()
        self.speller = SpellChecker()
        self.offline_speller = OfflineSpeller()
        self.offline = {
            ("ru", "en"): OfflineModel("ru", "en"),
            ("en", "ru"): OfflineModel("en", "ru"),
        }
        self.hymt = HyMTModel()
        self.mode = "auto"
        self.offline_engine = "fast"   # fast = Argos, quality = Tencent HY-MT
        self.last_offline_use = time.time()

    def fast_ready(self):
        return all(m.is_installed() for m in self.offline.values())

    def offline_ready(self):
        return self.hymt.is_installed() if self.offline_engine == "quality" else self.fast_ready()

    def models_loaded(self):
        return (self.hymt.loaded() or any(m.loaded() for m in self.offline.values())
                or self.offline_speller.loaded())

    def unload_models(self):
        """Выгрузить все офлайн-модели из памяти. Возвращает True, если что-то было загружено."""
        was = self.models_loaded()
        for m in self.offline.values():
            m.unload()
        self.hymt.unload()
        self.offline_speller.unload()
        if was:
            import gc
            gc.collect()
        return was

    def _offline(self, text, src, tgt):
        self.last_offline_use = time.time()
        if self.offline_engine == "quality":
            if not self.hymt.is_installed():
                raise RuntimeError("Качественная модель не скачана.")
            out = self.hymt.translate(text, src, tgt)
            self.last_offline_use = time.time()
            return out, "офлайн Hy-MT3" if self.hymt.path == self.hymt.target else "офлайн HY-MT1.5"
        model = self.offline[(src, tgt)]
        if not model.is_installed():
            raise RuntimeError("Быстрые офлайн-модели не скачаны.")
        out = model.translate(text)
        self.last_offline_use = time.time()
        return out, "офлайн"

    def _translate_core(self, text, src, tgt):
        if self.mode == "online":
            return self.online.translate(text, src, tgt)
        if self.mode == "offline":
            return self._offline(text, src, tgt)
        try:
            return self.online.translate(text, src, tgt, timeout=3)
        except Exception as e:
            log("online failed, fallback offline: %r" % e)
            log(f"сеть: прокси системы {urllib.request.getproxies() or 'нет'}, напрямую: {_NET['direct']}")
            if not self.offline_ready():
                raise RuntimeError("Нет интернета, а офлайн-модель не скачана.")
            result, how = self._offline(text, src, tgt)
            return result, how + " (нет сети)"

    def spell(self, text, punctuation=False):
        """Исправить опечатки (и, если нужно, пунктуацию). Команды чата «/g », «/w Ник » не трогаем."""
        text = text.strip()
        if not text:
            return text, 0, ""
        prefix, body = "", text
        m = WHISPER_CMD.match(text) or SLASH_CMD.match(text)
        if m:
            prefix, body = m.group(1), m.group(2)
        if self.mode == "offline":
            fixed, n, how = self.offline_speller.check(body, punctuation)
        else:
            # русскую пунктуацию лучше всего правит SAGE (если скачана): LanguageTool
            # почти не знает русских правил про запятые (обращения, вводные слова)
            sage_punct = punctuation and bool(CYR.search(body)) and self.offline_speller.sage_installed()
            try:
                fixed, n, how = self.speller.check(body, punctuation=punctuation and not sage_punct, timeout=3)
                if sage_punct:
                    try:
                        fixed, n2, _ = self.offline_speller.check(fixed, True)
                        n += n2
                        how += " + SAGE"
                        self.last_offline_use = time.time()
                    except Exception as e2:
                        log(f"sage punct failed: {e2!r}")
            except Exception as e:
                if self.mode == "online":
                    raise
                log(f"spell online failed, offline: {e!r}")
                fixed, n, how = self.offline_speller.check(body, punctuation)
                how += " (нет сети)"
        self.last_offline_use = time.time() if how.startswith("офлайн") else self.last_offline_use
        return prefix + fixed, n, how

    def translate(self, text, direction=None):
        """direction: ('ru','en'), ('en','ru') или None = определить само."""
        text = fix_mojibake(text).strip()
        if not text:
            return "", "пусто"
        prefix, body = "", text
        m = WHISPER_CMD.match(text) or SLASH_CMD.match(text)
        if m:
            prefix, body = m.group(1), m.group(2)
        auto = detect_direction(body)
        if direction is None:
            direction = auto
        if direction is None or auto != direction:
            return text, "без перевода"
        result, how = self._translate_core(apply_glossary(body, *direction), *direction)
        return prefix + result, how


