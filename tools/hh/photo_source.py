"""Photos from public Yandex Disk links: bounded download, sandboxed conversion."""

import hashlib
import http.client
import re
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from tools.hh import complaint, context, failure, pii

# Хосты открытых ссылок, которые бот принимает из текста Slack (ссылка после /d/).
LINK_HOSTS = frozenset({"disk.yandex.ru", "disk.yandex.com", "disk.360.yandex.ru", "yadi.sk"})
# Каждый адрес загрузки (включая перенаправления) обязан быть https без порта и на этих хостах.
FETCH_HOSTS = frozenset({"cloud-api.yandex.net", "downloader.disk.yandex.ru"})
FETCH_DOMAINS = ("disk.yandex.net", "storage.yandex.net")
IMAGE_MIME = frozenset({"image/jpeg", "image/png", "image/webp"})
KEY = re.compile(r"/d/([A-Za-z0-9_-]{5,64})(/.*)?")
# Slack оборачивает ссылку в <https://…|подпись>; голая ссылка в тексте тоже берётся целиком.
URL = re.compile(r"""https://[^\s<>"'`()|\]]+""")
MAX_BYTES = 40 * 1024 * 1024
LISTING_BYTES = 8 * 1024 * 1024
CHUNK = 1 << 20
HOPS = 5
CONVERT_TIMEOUT_S = 60
MAX_FULL_BYTES = 4 * 1024 * 1024
MAX_PREVIEW_BYTES = 1024 * 1024
_PHOTO_ENDINGS = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".avif", ".tif", ".tiff", ".psd", ".dng", ".cr2",
                  ".cr3", ".nef", ".arw", ".raf")
MAX_FOLDERS = 30  # one level below the linked folder

_KIND_TEXT = {
    "link": "Ссылка или адрес загрузки не подходит.",
    "unavailable": "Яндекс Диск не отдал нужные данные.",
    "too-large": "Файл или выборка слишком большие.",
    "not-a-picture": "Файл не оказался картинкой JPEG, PNG или WEBP.",
    "converter": "Не получилось подготовить картинку.",
}


@dataclass(frozen=True)
class Remote:
    name: str
    url: str
    size: int | None
    md5: str | None


@dataclass(frozen=True)
class Photo:
    name: str
    full: bytes
    preview: bytes


class SourceError(Exception):
    def __init__(self, kind: str):
        super().__init__(_KIND_TEXT.get(kind, kind))
        self.kind = kind


def disk_links(text: str) -> tuple[str, ...]:
    """Открытые ссылки Диска в порядке появления, без повторов."""
    seen: set[str] = set()
    links: list[str] = []
    for match in URL.findall(text):
        url = match.rstrip(".,;:!?)")  # пунктуация вслед за голой ссылкой — не часть адреса
        if url not in seen and _split_link(url) is not None:
            seen.add(url)
            links.append(url)
    return tuple(links)


def listing(link: str, *, opener=None, deadline: float | None = None, skipped: list | None = None) -> list[Remote]:
    """Картинки одной открытой ссылки: сам файл или папка с папками первого уровня; в skipped — снимки,
    которые открыть нельзя (HEIC и подобные): без них часть папки выглядела бы целой."""
    split = _split_link(link) if isinstance(link, str) else None
    if split is None:
        raise SourceError("link")
    key, subpath = split
    data = _resource(key, "/" + urllib.parse.unquote(subpath[1:]) if subpath else "/", opener, deadline)
    if data.get("type") == "file":
        entries = [data]
    else:
        entries = _folder_items(data)
        folders = [entry["path"] for entry in entries if isinstance(entry, dict) and entry.get("type") == "dir"
                   and isinstance(entry.get("path"), str)]
        if len(folders) > MAX_FOLDERS:  # A part of the pictures would look like all of them.
            raise SourceError("too-large")
        for path in folders:
            entries = [*entries, *_folder_items(_resource(key, path, opener, deadline))]
    found = [(entry, _remote(entry)) for entry in entries]
    if skipped is not None:
        skipped.extend(entry for entry, remote in found if remote is None and _photo_like(entry))
    return [remote for _, remote in found if remote is not None]


def _resource(key, path, opener, deadline):
    query = {"public_key": f"https://disk.yandex.ru/d/{key}", "limit": "500"}
    if path != "/":
        query["path"] = path
    url = "https://cloud-api.yandex.net/v1/disk/public/resources?" + urllib.parse.urlencode(query)
    body = _read(_response(url, opener, deadline), LISTING_BYTES, deadline, "unavailable")
    try:
        data = failure.strict_json_object(body.decode("utf-8"))
    except UnicodeDecodeError:
        data = None
    if data is None:
        raise SourceError("unavailable")
    return data


def choose(items: list[Remote], text: str, *, limit: int = 12) -> list[Remote]:
    """Файлы, чьи имена названы в тексте целыми словами; без имён — все, если не больше limit."""
    picked = [item for item in items if _mentioned(item.name, text)]
    if not picked:
        return list(items) if len(items) <= limit else []
    if len(picked) > limit:
        raise SourceError("too-large")
    return picked


def fetch(item: Remote, *, opener=None, deadline: float | None = None) -> bytes:
    """Скачивание одного файла с проверкой адресов, предела размера и md5."""
    if item.size is not None and item.size > MAX_BYTES:
        raise SourceError("too-large")
    response = _response(item.url, opener, deadline)
    length = response.headers.get("Content-Length")
    if length is not None and length.isdigit() and int(length) > MAX_BYTES:
        response.close()
        raise SourceError("too-large")
    data = _read(response, MAX_BYTES, deadline, "too-large")
    if item.md5 is not None and hashlib.md5(data).hexdigest() != item.md5.lower():
        raise SourceError("unavailable")
    return data


def convert(name: str, raw: bytes, *, limit=MAX_FULL_BYTES, runner=subprocess.run) -> Photo:
    """WebP для сайта и маленький JPEG через bwrap; сам процесс картинки не разбирает."""
    try:
        done = runner([*SANDBOX_ARGV, str(limit)], input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                      timeout=CONVERT_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise SourceError("converter") from None
    except OSError:
        raise SourceError("converter") from None
    if done.returncode == 3:
        raise SourceError("not-a-picture")
    if done.returncode == 2:
        raise SourceError("too-large")
    if done.returncode != 0:
        raise SourceError("converter")
    out = done.stdout or b""
    if len(out) < 5:
        raise SourceError("converter")
    full_len = int.from_bytes(out[:4], "big")
    if full_len > limit:
        raise SourceError("too-large")
    if full_len < 1 or len(out) < 4 + full_len + 1:
        raise SourceError("converter")
    full, preview = out[4:4 + full_len], out[4 + full_len:]
    if len(preview) > MAX_PREVIEW_BYTES:
        raise SourceError("too-large")
    return Photo(name, full, preview)


# Конвертер живёт в bwrap: только /usr на чтение, /tmp, без дома и без сети;
# Pillow остаётся в /usr/local/lib/python3.13/dist-packages внутри /usr.
_SANDBOX_CODE = r'''
import resource, sys

resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))
resource.setrlimit(resource.RLIMIT_CPU, (40, 40))
from io import BytesIO
from PIL import Image, ImageCms, ImageOps

Image.MAX_IMAGE_PIXELS = None  # предел пикселей задаёт своя проверка ниже
raw = sys.stdin.buffer.read()
try:
    image = Image.open(BytesIO(raw))
    if (image.format or "").upper() not in ("JPEG", "PNG", "WEBP"):
        sys.exit(3)
    if image.width * image.height > 60_000_000:
        sys.exit(2)
    image.load()
    image = ImageOps.exif_transpose(image)
except Exception:
    sys.exit(3)
try:
    profile = image.info.get("icc_profile")
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    flat = Image.new("RGB", image.size, (255, 255, 255))
    flat.paste(image, mask=image.getchannel("A"))
    image = flat
    if profile:
        try:
            image = ImageCms.profileToProfile(image, ImageCms.ImageCmsProfile(BytesIO(profile)),
                                              ImageCms.createProfile("sRGB"), outputMode="RGB")
        except Exception:
            pass  # ошибку профиля пропускаем: пиксели остаются как есть
    full = image.copy()
    full.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
    for quality in (82, 70, 55, 40):  # a picture full of detail gets smaller, not refused
        buf = BytesIO()
        full.save(buf, "WEBP", quality=quality, method=4)
        data_full = buf.getvalue()
        if len(data_full) <= int(sys.argv[1]):
            break
    preview = image.copy()
    preview.thumbnail((900, 900), Image.Resampling.LANCZOS)
    buf = BytesIO()
    preview.save(buf, "JPEG", quality=80)
    sys.stdout.buffer.write(len(data_full).to_bytes(4, "big"))
    sys.stdout.buffer.write(data_full)
    sys.stdout.buffer.write(buf.getvalue())
    sys.stdout.buffer.flush()
except Exception:
    sys.exit(4)
'''

SANDBOX_PREFIX = ("/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                  "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                  "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp")
SANDBOX_ARGV = (*SANDBOX_PREFIX, "/usr/bin/python3", "-I", "-c", _SANDBOX_CODE)


def _split_link(url: str) -> tuple[str, str] | None:
    """(ключ, путь) открытой ссылки либо None: логин, порт, query или # не подходят."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.username is not None or parts.password is not None
            or port is not None or parts.query or parts.fragment):
        return None
    match = KEY.fullmatch(parts.path or "")
    if match is None or parts.hostname not in LINK_HOSTS:
        return None
    return match.group(1), match.group(2) or ""


def _folder_items(data: dict) -> list:
    embedded = data.get("_embedded")
    items = embedded.get("items") if isinstance(embedded, dict) else None
    if not isinstance(items, list):
        raise SourceError("unavailable")
    if isinstance(embedded.get("total"), int) and embedded["total"] > len(items):  # a part would look like all of it
        raise SourceError("too-large")
    return items


def _remote(entry) -> Remote | None:
    if not isinstance(entry, dict):
        return None
    name, url = entry.get("name"), entry.get("file")
    mime = entry.get("mime_type")
    if (not isinstance(mime, str) or mime not in IMAGE_MIME or not isinstance(name, str) or not name
            or not isinstance(url, str) or not url):
        return None
    size, md5 = entry.get("size"), entry.get("md5")
    return Remote(name, url, size if type(size) is int else None, md5 if type(md5) is str else None)


def _photo_like(entry) -> bool:
    if not isinstance(entry, dict) or entry.get("type") == "dir":
        return False
    name, mime = entry.get("name"), entry.get("mime_type")
    return (isinstance(mime, str) and mime.startswith("image/")
            or isinstance(name, str) and name.lower().endswith(_PHOTO_ENDINGS))


def _mentioned(name: str, text: str) -> bool:
    stem = name.rpartition(".")[0]
    if not stem:
        return False
    # Буквы, цифры, _ и - продолжают имя: IMG_651 не совпадает с IMG_6513, _DSC1774 — с _DSC1774-2.
    return re.search(rf"(?<![\w-]){re.escape(stem)}(?![\w-])", text, re.IGNORECASE) is not None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Перенаправление не проходит само: каждый адрес проверяет _response.
    def http_error_301(self, req, fp, code, msg, headers):
        return fp

    http_error_302 = http_error_303 = http_error_307 = http_error_308 = http_error_301


def _fresh_opener():
    # Прокси из окружения не используются: пустой ProxyHandler заменяет дефолтный.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


_OPENER = _fresh_opener()


def _default_opener(url, *, timeout=None):
    if timeout is not None and timeout <= 0:
        raise SourceError("unavailable")
    try:
        return _OPENER.open(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise SourceError("unavailable") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SourceError("unavailable") from exc


def _response(url: str, opener, deadline: float | None):
    """Один GET с перенаправлениями; каждый адрес — https, порт по умолчанию, хост Яндекса."""
    open_url = _default_opener if opener is None else opener
    for _ in range(HOPS):
        url = _fetch_url(url)
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise SourceError("unavailable")
        response = open_url(url, timeout=remaining)
        status = response.status
        if 300 <= status < 400:
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise SourceError("unavailable")
            try:
                url = urllib.parse.urljoin(url, location)
            except ValueError:
                raise SourceError("unavailable") from None
            continue
        if not 200 <= status < 300:
            response.close()
            raise SourceError("unavailable")
        return response
    raise SourceError("unavailable")


def _fetch_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise SourceError("link") from None
    host = parts.hostname
    if (parts.scheme != "https" or host is None or parts.username is not None or parts.password is not None
            or (port is not None and port != 443) or parts.fragment):
        raise SourceError("link")
    if host in FETCH_HOSTS or any(host == domain or host.endswith("." + domain) for domain in FETCH_DOMAINS):
        return url
    raise SourceError("link")


def _read(response, limit: int, deadline: float | None, kind: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = response.read1(CHUNK)  # what has arrived: read() would wait for the whole piece past the deadline
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise SourceError(kind)
            chunks.append(chunk)
            if deadline is not None and time.monotonic() > deadline:
                raise SourceError("unavailable")
    except (OSError, http.client.HTTPException):
        raise SourceError("unavailable") from None
    finally:
        response.close()
    return b"".join(chunks)


# --- What one staff thread says about photos ------------------------------------

VIEW_LIMIT = 12
_LINK = re.compile(r"<(https?://[^|>\s]+)(?:\|[^>]*)?>|(https?://[^\s<>|]+)")
_SITE_PAGE = re.compile(r"https?://(?:www\.)?hollywool(?:-test)?\.ru(/catalog(?:/[a-z0-9_-]{1,100}){1,6})/?(?:[?#].*)?")
_PICTURE = re.compile(r"(?<![\w./-])(?:[\w-]{1,80}(?: ?\(\d{1,3}\))?\.(?:jpe?g|png|webp)"
                      r"|_?(?:IMG|DSC[FN]?|PXL|DJI)[_-]?\d{3,}(?:[_-]\d{1,6})*(?: ?\(\d{1,3}\))?)(?![\w-])", re.IGNORECASE)
ERROR_TEXT = {
    "link": "Ссылка на Диск не подходит: нужна открытая ссылка на папку или файл.",
    "unavailable": "Файлы по ссылке на Диск сейчас не открываются.",
    "too-large": "Снимков по ссылке слишком много, или файл слишком большой.",
    "not-a-picture": "Среди файлов есть такой, который не открывается как фото.",
    "converter": "Не удалось подготовить снимки, передай координатору.",
}
SKIPPED_TEXT = ("В папке есть ещё снимки, которые бот открыть не может (HEIC и подобные): {}. "
                "Если нужны и они, спроси автора о JPEG или PNG.")
HIDDEN_NOW = "Не все нынешние фото страницы открываются, менять их вслепую нельзя. Передай координатору."


def _plain(text):
    """One spelling of a name: Slack and phones bring double or unbreakable spaces, a Mac splits «й» in two."""
    return re.sub(r"[^\S\n]+", " ", unicodedata.normalize("NFC", text))


def _personal(path):
    """The model sees page paths as they are, so one with a phone or a card number is not offered."""
    return re.search(r"\d{9}", path) is not None or pii.mask_cards(pii.mask_phones(path)) != path


class Mentions:
    """Replaces the links and picture names of a thread with numbers that survive masking."""

    def __init__(self):
        self.pages, self.links, self.pictures = [], [], []
        self.text = ""  # everything the staff wrote, to check names against the folder
        self.exact = {}  # the same by message as Slack gave it, to notice an edit of a single letter

    @staticmethod
    def _number(known, value):
        if value not in known:
            known.append(value)
        return known.index(value) + 1

    def _link(self, match):
        url = match[1] or match[2]
        if (page := _SITE_PAGE.fullmatch(url)) and not _personal(page[1]):
            return f"страница {self._number(self.pages, page[1] + '/')}"
        # Slack marks where its own link ends, so brackets of a file name belong to it.
        links = (url,) if match[1] and _split_link(url) is not None else disk_links(url)
        if links:
            return f"папка {self._number(self.links, links[0])} на Диске"
        return match[0]

    def _picture(self, match):
        before = match.string[max(0, match.start() - 64):match.start()]
        before = complaint._PIECES.sub(complaint._decode_piece, before)  # as the mask after this will see it
        name = match[0] + re.match(r"\S{0,64}", match.string[match.end():])[0]
        # A part of an address or a phone stays in place, so that the mask after this still sees the whole of it.
        if (re.search(r"[^\s\"'«“„(\[,;:>|—–]$", before)
                or pii.mask_free_text(before + name) != pii.mask_free_text(before) + pii.mask_free_text(name)):
            return match[0]
        return f"снимок {self._number(self.pictures, match[0].casefold())}"

    def still_in(self, now):
        """Nothing the model has read was edited or deleted since; what was added is for the watermark to judge."""
        return self.exact.items() <= now.exact.items()

    def hide(self, message):
        self.exact[message.get("ts")] = context._message_text(message)  # also the words of blocks without a text
        text = message.get("text")
        if not isinstance(text, str):
            return message
        text = _plain(_LINK.sub(self._link, text))
        self.text += text.casefold() + "\n"
        text = _PICTURE.sub(self._picture, text)
        return {**message, "text": text}


@dataclass(frozen=True)
class View:
    page: str
    expected: tuple[int, ...]  # ids on the page now, in order
    photos: dict[str, int | bytes]  # what `now/1` and `new/1` stand for
    files: dict[str, bytes]  # small copies for the model
    info: dict


def view(page, shown, mentions, *, deadline, opener=None, runner=subprocess.run):
    """The pictures of a page next to the ones offered by staff. Trouble with the offered ones is
    reported to the model: removing or reordering the present photos needs none of them."""
    if "error" in shown:
        return View(page, (), {}, {}, {"page": page, "error": shown["error"]})
    if not all(preview for _, preview in shown["photos"]):  # The model must not move or drop what it cannot see.
        return View(page, (), {}, {}, {"page": page, "error": HIDDEN_NOW})
    photos, files = {}, {}
    for number, (photo, preview) in enumerate(shown["photos"], 1):
        photos[f"now/{number}"] = photo
        files[f"now/{number}"] = preview
    info = {"page": page, "title": pii.mask_free_text(shown["title"]), "now": list(photos)}
    if shown["kind"] == "section":
        info["single"] = True
    new, new_files, note = offered(mentions, deadline=deadline, opener=opener, runner=runner)
    photos |= new
    files |= new_files
    info.update(note)
    return View(page, tuple(photo for photo, _ in shown["photos"]), photos, files, info)


def offered(mentions, *, deadline, opener=None, runner=subprocess.run):
    """The pictures staff linked to, as `new/N` for the model: (full, small copies, info for result.json).
    Used for a catalogue page and, without a page, for a chosen content block."""
    if not mentions.links:
        return {}, {}, {}
    try:
        new, missing, same, trouble, skipped = _offered(mentions, deadline, opener, runner)
    except SourceError as error:
        return {}, {}, {"error": ERROR_TEXT[error.kind]}
    photos = {f"new/{number}": photo.full for number, photo in new.items()}
    files = {f"new/{number}": photo.preview for number, photo in new.items()}
    info = {"new": [f"new/{number}" for number in sorted(new)]}
    if missing:
        info["missing"] = [f"снимок {number}" for number in missing]
    if same:
        info["same"] = same  # the other numbers of a picture already listed
    if trouble is not None:
        info["error"] = "Открылись не все ссылки сотрудника, снимки только из остальных. " + ERROR_TEXT[trouble.kind]
    elif not new:
        info["error"] = "Снимков по ссылке много или нет совсем, а в просьбе они не названы по имени."
    if skipped:
        info["error"] = " ".join(filter(None, (info.get("error"), SKIPPED_TEXT.format(skipped))))
    return photos, files, info


_CAMERA = re.compile(r"_?(?:img|dsc[fn]?|pxl|dji)[_-]?\d", re.IGNORECASE)
_ASIDE = re.compile(r"\s*(?:главн|основн|облож|перв|втор|трет|последн|вместо|это|на |для |как |в |из )", re.IGNORECASE)
_WORD_BEFORE = re.compile(r"(?:^|[^\w-])([\w-]+) $")
_VERSION = re.compile(r"ретуш|обраб|финал|исправ|копия|нов(?:ый|ая|ое)$|final|edit|retouch|copy|new$")  # of a picture
_ENDING = re.compile(r"\.(?:jpe?g|png|webp)$")
# Words that stand before a file name without being its beginning.
_NOT_OF_A_NAME = frozenset("""поставь поставьте поставить добавь добавьте добавить замени замените заменить убери уберите
сделай сделайте сделать обложку обложке возьми возьмите взять используй используйте нужно нужен нужна надо на и или вместо а с со из к от до это вот потом затем
сначала первым первой вторым второй третьим последним главным главной файл файла файлы фото фотку фотографию фотография
снимок снимка снимки картинку картинка изображение имя именем названием под""".split())


# Between two names; «IMG_1 на белом.jpg» is one name, unless the folder has «белом.jpg».
_APART = _NOT_OF_A_NAME - frozenset("на с со из к от до под имя именем".split())


def _spellings(name):
    """How staff may write a file: in full or without the ending. «главное фото» for «главное фото.jpg» is more likely
    plain words, and «IMG_1.jpg» is not «IMG_1.jpg.webp»."""
    name = name.casefold()
    stem = name.rpartition(".")[0]
    plain = " " in stem and not _CAMERA.match(stem)
    return {name} if not stem or plain or _ENDING.search(stem) else {name, stem}


def _named(key, items, text):
    """The file behind a name in the thread, or None when that is not certain.

    The number stands where a name was cut out of the text, maybe only a part of it: the folder has
    «белый фон.jpg» for «фон.jpg» and «IMG_1 (ретушь).jpg» for «IMG_1». The longest name around it is meant."""
    names = [(name, item) for item in items
             for name in _spellings(item.name) if name in text]
    spans = [(*match.span(), item) for name, item in names
             for match in re.finditer(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text)]
    meant = {}
    for match in re.finditer(rf"(?<![\w./-]){re.escape(key)}(?![\w-])", text):
        around = [(end - start, end, item) for start, end, item in spans if start <= match.start() and match.end() <= end]
        longest, end = max((found[:2] for found in around), default=(0, match.end()))
        meant.update((item.url, item) for length, _, item in around if length == longest)
        before = _WORD_BEFORE.search(text[:match.start()])
        if (longest == len(key) and "." in key and (not _CAMERA.match(key) or before and _VERSION.match(before[1]))
                and before and (before[1] not in _NOT_OF_A_NAME or before[0][0] in "«„“\"'")):
            return None  # «белый фон.jpg» that is not in the folder is not «фон.jpg»; staff is asked.
        # «IMG_1 (ретушь).jpg» or «IMG_1.edit.jpg» that is not in the folder is not «IMG_1.jpg».
        rest = text[end:]
        if around and not re.match(r"$|[\s,;:!?()\[\]»”\"'…—–<>|*_~`]|\.(?!\w)", rest):
            return None  # «IMG_1+1.jpg» and «IMG_1.HEIC» are names of other files
        # «IMG_1 2.jpg» or «IMG_1 финал.jpg» that is not in the folder is not «IMG_1.jpg» either.
        tail = None if _ENDING.search(text[:end]) else re.match(r"((?: [\w-]+){1,3})\.(?:jpe?g|png|webp)(?!\w)", rest)
        if (tail and not any(word in _APART or _CAMERA.match(word) for word in tail[1].split())
                and not any(end < start and stop == end + len(tail[0]) for start, stop, _ in spans)):
            return None
        aside = re.match(r" ?\(([^()\n]*)\)", rest)
        if aside and not _ASIDE.match(aside[1]):
            return None  # «IMG_1 (ретушь)» may be the name of another file: staff is asked
        if not around or re.match(r"(?: ?\([^()\n]*\)|[\w-]|\.(?=\w))*\.(?:jpe?g|png|webp)(?!\w)", rest):
            return None
    return next(iter(meant.values())) if len(meant) == 1 else None


def _offered(mentions, deadline, opener, runner):
    found, trouble, skipped = {}, None, []
    for link in mentions.links:
        try:
            found.update((item.url, replace(item, name=_plain(item.name))) for item in listing(link, opener=opener, deadline=deadline, skipped=skipped))
        except SourceError as error:  # The staff may have sent a working link after a broken one.
            trouble = error
    if trouble is not None and not found:
        raise trouble
    whole = [item.name for item in found.values()
             if " " in item.name and any(name in mentions.text for name in _spellings(item.name))]
    items = choose(list(found.values()), " ".join((*mentions.pictures, *whole)), limit=VIEW_LIMIT)
    numbers = {number: item for number, key in enumerate(mentions.pictures, 1)
               if (item := _named(key, list(found.values()), mentions.text)) is not None}
    first = {}  # «IMG_1 финал.jpg» was cut in two: one file keeps one number, or it would go to the page twice
    for number, item in numbers.items():
        first.setdefault(item.url, number)
    same = {f"снимок {number}": f"new/{first[item.url]}" for number, item in numbers.items() if first[item.url] != number}
    missing = [number for number in range(1, len(mentions.pictures) + 1) if number not in numbers]
    numbers = {number: item for number, item in numbers.items() if first[item.url] == number}
    known = {item.url for item in numbers.values()}
    if len(known | {item.url for item in items}) > VIEW_LIMIT:
        raise SourceError("too-large")
    for spare, item in enumerate((item for item in items if item.url not in known), len(mentions.pictures) + 1):
        numbers[spare] = item

    def prepare(item):
        return convert(item.name, fetch(item, opener=opener, deadline=deadline), runner=runner)

    with ThreadPoolExecutor(max_workers=3) as pool:
        ready = dict(zip(numbers, pool.map(prepare, numbers.values()), strict=True))
    return ready, missing, same, trouble, len(skipped) if missing or not mentions.pictures else 0
