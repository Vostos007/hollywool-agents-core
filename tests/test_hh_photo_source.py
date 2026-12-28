"""No-network contract tests: opener and runner are fakes.

convert in the real bwrap is tested in test_hh_site_photos.py."""

import hashlib
import http.client
import json
import subprocess
import time
import urllib.parse
import urllib.request

import pytest

from tools.hh import photo_source
from tools.hh.photo_source import (
    Photo,
    Remote,
    SourceError,
    choose,
    convert,
    disk_links,
    fetch,
    listing,
)


class FakeResponse:
    def __init__(self, status=200, body=b"", location=None, headers=None, read_delay=0.0):
        self.status = status
        self.body = body
        self.headers = headers if headers is not None else ({"Location": location} if location else {})
        self.read_delay = read_delay
        self.closed = False

    def read1(self, size):
        if self.read_delay:
            time.sleep(self.read_delay)
        data, self.body = self.body[:size], self.body[size:]
        return data

    def close(self):
        self.closed = True


class ScriptedOpener:
    """Каждый вызов выдаёт следующий ответ сценария; лишний вызов — ошибка теста."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, *, timeout=None):
        self.calls.append((url, timeout))
        if not self.responses:
            raise AssertionError(f"unexpected request: {url}")
        return self.responses.pop(0)


def json_response(payload):
    return FakeResponse(body=json.dumps(payload).encode("utf-8"))


def remote(name, url="https://downloader.disk.yandex.ru/x", size=None, md5=None):
    return Remote(name, url, size, md5)


def remotes(*names):
    return [remote(name, f"https://downloader.disk.yandex.ru/{name}") for name in names]


def fake_run(stdout=b"", returncode=0, calls=None):
    def runner(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=b"")
    return runner


def sandbox_output(full, preview):
    return len(full).to_bytes(4, "big") + full + preview


# --- disk_links ---


def test_disk_links_slack_markup_order_and_no_repeats():
    text = "вот <https://disk.yandex.ru/d/aBc-9_xy|фото с отпуска>, дубль <https://disk.yandex.ru/d/aBc-9_xy> " \
           "и ещё https://yadi.sk/d/same1key, конец"
    assert disk_links(text) == ("https://disk.yandex.ru/d/aBc-9_xy", "https://yadi.sk/d/same1key")


def test_disk_links_bare_link_with_trailing_punctuation():
    assert disk_links("держи https://disk.yandex.ru/d/ab_cd-123, пожалуйста.") == \
        ("https://disk.yandex.ru/d/ab_cd-123",)


@pytest.mark.parametrize("link", [
    "https://disk.yandex.ru/d/aaaaa",
    "https://disk.yandex.ru/d/" + "a" * 64,
    "https://disk.yandex.com/d/ab_cd-123",
    "https://disk.360.yandex.ru/d/ab_cd-123",
    "https://yadi.sk/d/ab_cd-123",
    "https://disk.yandex.ru/d/ab_cd-123/folder/sub%20dir/shot.jpg",
])
def test_disk_links_accepts_public_disk_addresses(link):
    assert disk_links(f"текст {link}, остальное мимо") == (link,)


@pytest.mark.parametrize("link", [
    "http://disk.yandex.ru/d/ab_cd-123",
    "https://disk.yandex.ru:443/d/ab_cd-123",
    "https://user@disk.yandex.ru/d/ab_cd-123",
    "https://user:pw@disk.yandex.ru/d/ab_cd-123",
    "https://disk.yandex.ru/d/ab_cd-123?x=1",
    "https://disk.yandex.ru/d/ab_cd-123#frag",
    "https://disk.yandex.ru/d/abc1",
    "https://disk.yandex.ru/d/" + "a" * 65,
    "https://disk.yandex.org/d/ab_cd-123",
    "https://sub.disk.yandex.ru/d/ab_cd-123",
    "https://example.com/d/ab_cd-123",
    "https://disk.yandex.ru/i/ab_cd-123",
])
def test_disk_links_rejects_other_addresses(link):
    assert disk_links(f"вот {link} не подходит") == ()


# --- listing ---


@pytest.mark.parametrize("text", ["ivan-petrov!IMG_1234@example.com", "+7 (999) 123-45-67.jpg", "+7 999 123-45-67.jpg",
                                  "+7 (999) 12  345-67.jpg", "+7 (999) 12 -345-67.jpg", "+7 999 123 - 45-67.jpg"])
def test_a_part_of_a_contact_is_not_a_picture_name(text):
    assert hidden(photo_source.Mentions(), text) == " ".join(text.split())


def test_a_phone_with_encoded_spaces_keeps_its_end():
    text = "+7 999&amp;nbsp;12 345-67.jpg"
    assert hidden(photo_source.Mentions(), text) == text


def test_one_file_keeps_one_number(monkeypatch):
    stub_disk(monkeypatch, ["IMG_1234.jpg", "IMG_1234 финал.jpg"])
    mentions = photo_source.Mentions()
    message = hidden(mentions, "Поставь IMG_1234 финал.jpg https://disk.yandex.ru/d/AbCdE")
    view = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None)
    assert "снимок 1 снимок 2" in str(message)
    assert list(view.photos.values()).count("IMG_1234 финал.jpg".encode()) == 1
    assert view.info["same"] == {"снимок 2": "new/1"} and "missing" not in view.info


def test_named_pictures_stay_within_the_limit(monkeypatch):
    names = [f"IMG_{number}.edit.jpg" for number in range(100, 101 + photo_source.VIEW_LIMIT)]
    stub_disk(monkeypatch, names)
    mentions = photo_source.Mentions()
    hidden(mentions, " ".join(names) + " https://disk.yandex.ru/d/AbCdE")
    view = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None)
    assert "new" not in view.info and view.info["error"] == photo_source.ERROR_TEXT["too-large"]


def test_folder_longer_than_one_answer_is_not_shown_in_part():
    opener = ScriptedOpener(json_response({"type": "dir", "name": "f", "_embedded": {"items": [], "total": 501}}))
    with pytest.raises(SourceError, match="слишком большие"):
        listing("https://disk.yandex.ru/d/ab_cd-123", opener=opener)


def test_too_many_nested_folders_are_not_shown_in_part():
    items = [{"name": str(n), "type": "dir", "path": f"/{n}"} for n in range(photo_source.MAX_FOLDERS + 1)]
    opener = ScriptedOpener(json_response({"type": "dir", "name": "f", "_embedded": {"items": items}}))
    with pytest.raises(SourceError, match="слишком большие"):
        listing("https://disk.yandex.ru/d/ab_cd-123", opener=opener)


def test_listing_keeps_picture_files_and_skips_nested_folders():
    items = [
        {"name": "a.jpg", "type": "file", "mime_type": "image/jpeg",
         "file": "https://downloader.disk.yandex.ru/1", "size": 10, "md5": "0" * 32},
        {"name": "nested", "type": "dir"},
        {"name": "b.png", "type": "file", "mime_type": "image/png",
         "file": "https://downloader.disk.yandex.ru/2"},
        {"name": "c.txt", "type": "file", "mime_type": "text/plain",
         "file": "https://downloader.disk.yandex.ru/3", "size": 1},
        {"name": "d.jpg", "type": "file", "mime_type": "image/jpeg"},
        {"name": "f.jpg", "type": "file", "mime_type": [], "file": "https://downloader.disk.yandex.ru/f"},
        {"name": "e.webp", "type": "file", "mime_type": "image/webp",
         "file": "https://downloader.disk.yandex.ru/4", "size": 5, "md5": "F" * 32},
    ]
    opener = ScriptedOpener(json_response({"type": "dir", "name": "f", "_embedded": {"items": items}}))
    assert listing("https://disk.yandex.ru/d/ab_cd-123", opener=opener) == [
        Remote("a.jpg", "https://downloader.disk.yandex.ru/1", 10, "0" * 32),
        Remote("b.png", "https://downloader.disk.yandex.ru/2", None, None),
        Remote("e.webp", "https://downloader.disk.yandex.ru/4", 5, "F" * 32),
    ]
    [(url, _timeout)] = opener.calls
    assert url.startswith("https://cloud-api.yandex.net/v1/disk/public/resources?")
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(url).query) == {
        "public_key": ["https://disk.yandex.ru/d/ab_cd-123"], "limit": ["500"]}


def test_listing_file_link_sends_key_and_decoded_path():
    opener = ScriptedOpener(json_response(
        {"type": "file", "name": "фото 1.jpg", "mime_type": "image/jpeg",
         "file": "https://downloader.disk.yandex.ru/9", "size": 7, "md5": "1" * 32}))
    link = "https://yadi.sk/d/ab_cd-123/folder/%D1%84%D0%BE%D1%82%D0%BE%201.jpg"
    assert listing(link, opener=opener) == [
        Remote("фото 1.jpg", "https://downloader.disk.yandex.ru/9", 7, "1" * 32)]
    [(url, _timeout)] = opener.calls
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(url).query) == {
        "public_key": ["https://disk.yandex.ru/d/ab_cd-123"], "limit": ["500"],
        "path": ["/folder/фото 1.jpg"]}


def test_listing_single_non_picture_file_is_empty():
    opener = ScriptedOpener(json_response(
        {"type": "file", "name": "doc.pdf", "mime_type": "application/pdf",
         "file": "https://downloader.disk.yandex.ru/9", "size": 7}))
    assert listing("https://disk.yandex.ru/d/ab_cd-123/doc.pdf", opener=opener) == []


@pytest.mark.parametrize("bad_link", [
    "https://example.com/d/ab_cd-123",
    "https://disk.yandex.ru/d/ab_cd-123?x=1",
    "не ссылка",
])
def test_listing_rejects_links_that_are_not_public_disk_links(bad_link):
    with pytest.raises(SourceError) as caught:
        listing(bad_link, opener=ScriptedOpener())
    assert caught.value.kind == "link"


@pytest.mark.parametrize("response", [
    FakeResponse(status=404),
    FakeResponse(status=503, body=b"err"),
    FakeResponse(body=b"not json"),
    FakeResponse(body='["массив"]'.encode()),
    FakeResponse(body=b'{"type":"dir","name":"x"}'),
    FakeResponse(body=b'{"type":"dir","_embedded":{"items":"no"}}'),
])
def test_listing_maps_broken_answers_to_unavailable(response):
    with pytest.raises(SourceError) as caught:
        listing("https://disk.yandex.ru/d/ab_cd-123", opener=ScriptedOpener(response))
    assert caught.value.kind == "unavailable"


def test_listing_stops_at_deadline_before_the_request():
    opener = ScriptedOpener()
    with pytest.raises(SourceError) as caught:
        listing("https://disk.yandex.ru/d/ab_cd-123", opener=opener, deadline=time.monotonic() - 1)
    assert caught.value.kind == "unavailable" and not opener.calls


# --- choose ---


def test_choose_matches_whole_words_case_and_extension_insensitive():
    items = remotes("IMG_651.JPG", "weekend.webp")
    assert choose(items, "возьми img_651.jpg и WEEKEND для сайта") == items
    assert choose(remotes("IMG_651.jpg", "nope.jpg"), "нужен img_651") == remotes("IMG_651.jpg")


def test_choose_never_matches_name_inside_a_longer_name():
    items = remotes("IMG_651.jpg", "_DSC1774.jpg", "marker.jpg")
    assert choose(items, "прислали IMG_6513 и _DSC1774-2") == items


def test_choose_all_when_no_name_and_small_folder():
    items = remotes(*[f"p{i}.jpg" for i in range(12)])
    assert choose(items, "выложи всё") == items


def test_choose_empty_when_no_name_and_big_folder():
    items = remotes(*[f"p{i}.jpg" for i in range(13)])
    assert choose(items, "выложи всё") == []


def test_choose_too_many_matches():
    items = remotes(*[f"shot{i}.jpg" for i in range(13)])
    with pytest.raises(SourceError) as caught:
        choose(items, " ".join(f"shot{i}" for i in range(13)))
    assert caught.value.kind == "too-large"


def test_choose_exact_limit_matches_is_fine():
    items = remotes(*[f"shot{i}.jpg" for i in range(12)])
    assert choose(items, " ".join(f"shot{i}" for i in range(12))) == items


def test_choose_limit_is_a_parameter():
    items = remotes("a.jpg", "b.jpg", "c.jpg")
    assert choose(items, "a b", limit=2) == items[:2]
    with pytest.raises(SourceError):
        choose(items, "a b c", limit=2)


# --- fetch ---


def test_fetch_returns_checked_bytes():
    data = b"jpeg bytes here"
    item = remote("a.jpg", size=len(data), md5=hashlib.md5(data).hexdigest())
    opener = ScriptedOpener(FakeResponse(body=data, headers={"Content-Length": str(len(data))}))
    assert fetch(item, opener=opener) == data
    assert opener.calls == [("https://downloader.disk.yandex.ru/x", None)]


def test_fetch_follows_redirects_only_on_allowed_hosts():
    data = b"picture"
    opener = ScriptedOpener(FakeResponse(status=302, location="https://storage.yandex.net/obj-1"),
                            FakeResponse(body=data))
    assert fetch(remote("a.jpg"), opener=opener) == data
    assert [url for url, _ in opener.calls] == ["https://downloader.disk.yandex.ru/x",
                                                "https://storage.yandex.net/obj-1"]


def test_fetch_accepts_relative_redirect_on_same_host():
    data = b"ok"
    opener = ScriptedOpener(FakeResponse(status=302, location="/next"), FakeResponse(body=data))
    assert fetch(remote("a.jpg"), opener=opener) == data
    assert opener.calls[1][0] == "https://downloader.disk.yandex.ru/next"


@pytest.mark.parametrize("location", [
    "https://evil.com/steal",
    "http://downloader.disk.yandex.ru/x",
    "https://evil-disk.yandex.net.example.com/x",
    "https://xstorage.yandex.net/x",
    "https://disk.yandex.net:8443/x",
    "https://user@disk.yandex.net/x",
])
def test_fetch_refuses_redirects_outside_yandex_https_hosts(location):
    opener = ScriptedOpener(FakeResponse(status=302, location=location))
    with pytest.raises(SourceError) as caught:
        fetch(remote("a.jpg"), opener=opener)
    assert caught.value.kind == "link"


@pytest.mark.parametrize("url", [
    "https://xstorage.yandex.net/x",
    "https://evil-disk.yandex.net.example.com/x",
    "http://downloader.disk.yandex.ru/x",
    "https://downloader.disk.yandex.ru:8443/x",
])
def test_fetch_checks_the_first_address_too(url):
    opener = ScriptedOpener()
    with pytest.raises(SourceError) as caught:
        fetch(remote("a.jpg", url), opener=opener)
    assert caught.value.kind == "link" and not opener.calls


def test_fetch_refuses_known_oversize_before_the_request():
    opener = ScriptedOpener()
    with pytest.raises(SourceError) as caught:
        fetch(remote("big.jpg", size=photo_source.MAX_BYTES + 1), opener=opener)
    assert caught.value.kind == "too-large" and not opener.calls


def test_fetch_refuses_oversize_content_length_and_stream(monkeypatch):
    monkeypatch.setattr(photo_source, "MAX_BYTES", 100)
    by_header = ScriptedOpener(FakeResponse(headers={"Content-Length": "101"}))
    with pytest.raises(SourceError) as caught:
        fetch(remote("big.jpg"), opener=by_header)
    assert caught.value.kind == "too-large" and by_header.calls
    by_stream = ScriptedOpener(FakeResponse(body=b"x" * 101))
    with pytest.raises(SourceError) as caught:
        fetch(remote("big.jpg"), opener=by_stream)
    assert caught.value.kind == "too-large"


def test_fetch_checks_md5():
    data = b"picture bytes"
    good = remote("a.jpg", md5=hashlib.md5(data).hexdigest().upper())
    assert fetch(good, opener=ScriptedOpener(FakeResponse(body=data))) == data
    with pytest.raises(SourceError) as caught:
        fetch(remote("a.jpg", md5="0" * 32), opener=ScriptedOpener(FakeResponse(body=data)))
    assert caught.value.kind == "unavailable"


def test_fetch_stops_at_deadline_during_the_stream():
    opener = ScriptedOpener(FakeResponse(body=b"x" * 4096, read_delay=0.3))
    with pytest.raises(SourceError) as caught:
        fetch(remote("a.jpg"), opener=opener, deadline=time.monotonic() + 0.05)
    assert caught.value.kind == "unavailable"


def test_fetch_gives_up_after_too_many_redirects():
    hops = [FakeResponse(status=302, location=f"https://downloader.disk.yandex.ru/hop{i}")
            for i in range(photo_source.HOPS)]
    with pytest.raises(SourceError) as caught:
        fetch(remote("a.jpg"), opener=ScriptedOpener(*hops))
    assert caught.value.kind == "unavailable"


def test_fetch_maps_error_statuses_and_headless_redirects():
    for response in (FakeResponse(status=404), FakeResponse(status=503), FakeResponse(status=302),
                     FakeResponse(status=302, location="https://[bad")):
        with pytest.raises(SourceError) as caught:
            fetch(remote("a.jpg"), opener=ScriptedOpener(response))
        assert caught.value.kind == "unavailable"


def test_default_opener_ignores_environment_proxies(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    chain = photo_source._fresh_opener().handle_open.get("https", ())
    assert not [h for h in chain if isinstance(h, urllib.request.ProxyHandler) and h.proxies]


# --- convert: классификация результатов песочницы ---


def test_convert_passes_the_sandbox_argv_and_raw_input():
    calls = []
    photo = convert("a.jpg", b"raw", runner=fake_run(sandbox_output(b"full", b"prev"), calls=calls))
    assert photo == Photo("a.jpg", b"full", b"prev")
    [(argv, kwargs)] = calls
    assert argv[:len(photo_source.SANDBOX_PREFIX)] == list(photo_source.SANDBOX_PREFIX)
    assert argv[-5:] == ["/usr/bin/python3", "-I", "-c", photo_source._SANDBOX_CODE, str(photo_source.MAX_FULL_BYTES)]
    assert kwargs["input"] == b"raw" and kwargs["timeout"] == 60 and kwargs["check"] is False


@pytest.mark.parametrize(("stdout", "returncode", "kind"), [
    (b"", 0, "converter"),
    (b"\x00\x00", 0, "converter"),
    (sandbox_output(b"", b"prev"), 0, "converter"),
    (b"\x00\x00\x00\x05ab", 0, "converter"),
    (b"x", 3, "not-a-picture"),
    (b"x", 2, "too-large"),
    (b"x", 1, "converter"),
    (b"", 4, "converter"),
])
def test_convert_classifies_sandbox_results(stdout, returncode, kind):
    with pytest.raises(SourceError) as caught:
        convert("a.jpg", b"raw", runner=fake_run(stdout, returncode))
    assert caught.value.kind == kind


def test_convert_rejects_oversize_full_and_preview():
    huge_full = (5 * 1024 * 1024).to_bytes(4, "big") + b"x" * 10
    with pytest.raises(SourceError) as caught:
        convert("a.jpg", b"raw", runner=fake_run(huge_full))
    assert caught.value.kind == "too-large"
    huge_preview = (1).to_bytes(4, "big") + b"f" + b"p" * (2 * 1024 * 1024)
    with pytest.raises(SourceError) as caught:
        convert("a.jpg", b"raw", runner=fake_run(huge_preview))
    assert caught.value.kind == "too-large"


def test_convert_maps_launch_failures():
    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 60)

    with pytest.raises(SourceError) as caught:
        convert("a.jpg", b"raw", runner=timeout)
    assert caught.value.kind == "converter"

    def missing(argv, **kwargs):
        raise FileNotFoundError("bwrap")

    with pytest.raises(SourceError) as caught:
        convert("a.jpg", b"raw", runner=missing)
    assert caught.value.kind == "converter"


# --- mentions and view ---------------------------------------------------------


def hidden(mentions, text):
    return mentions.hide({"text": text})["text"]


def test_links_and_picture_names_become_stable_numbers():
    mentions = photo_source.Mentions()
    page = "https://hollywool-test.ru/catalog/outlet"
    assert hidden(mentions, f"<{page}/?x=1|тут> IMG_6513.JPG и _DSC1774-2, <https://disk.yandex.ru/d/AbCdE|фото>") == (
        "страница 1 снимок 1 и снимок 2, папка 1 на Диске")
    assert hidden(mentions, f"img_6513 на {page}/ и IMG_65130") == "снимок 3 на страница 1 и снимок 4"
    assert mentions.pages == ["/catalog/outlet/"]
    assert mentions.pictures == ["img_6513.jpg", "_dsc1774-2", "img_6513", "img_65130"]


@pytest.mark.parametrize("text", [
    "промокод SALE2026", "https://hollywool-test.ru/personal/", "https://evil.example/catalog/x/",
    "https://hollywool-test.ru.evil.example/catalog/x/", "заказ 12345", "https://example.com/a/IMG_6513.jpg",
])
def test_other_words_and_links_stay_for_the_mask(text):
    mentions = photo_source.Mentions()
    assert hidden(mentions, text) == text
    assert not (mentions.pages or mentions.links or mentions.pictures)


SHOWN = {"kind": "element", "title": "X", "photos": [(10, b"a"), (11, b"b")]}


def stub_disk(monkeypatch, names):
    monkeypatch.setattr(photo_source, "listing", lambda *_, **__: [remote(n, f"https://x/{i}") for i, n in enumerate(names)])
    monkeypatch.setattr(photo_source, "fetch", lambda item, **_: item.name.encode())
    monkeypatch.setattr(photo_source, "convert", lambda name, raw, **_: photo_source.Photo(name, raw, b"s" + raw))


def test_view_numbers_pictures_as_the_thread_does(monkeypatch):
    stub_disk(monkeypatch, ["a.jpg", "IMG_200.jpg", "IMG_100.jpg"])
    mentions = photo_source.Mentions()
    hidden(mentions, "IMG_100 IMG_999 IMG_200 https://disk.yandex.ru/d/AbCdE")
    view = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None)
    assert view.photos == {"now/1": 10, "now/2": 11, "new/1": b"IMG_100.jpg", "new/3": b"IMG_200.jpg"}
    assert view.files == {"now/1": b"a", "now/2": b"b", "new/1": b"sIMG_100.jpg", "new/3": b"sIMG_200.jpg"}
    assert view.expected == (10, 11)
    assert view.info["missing"] == ["снимок 2"]


@pytest.mark.parametrize(("text", "found"), [
    ("Поставь 01.png", {"new/1": b"01.png", "new/2": b"01.jpg"}),
    ("Поставь 01.jpg", {"new/1": b"01.jpg", "new/2": b"01.png"}),
    ("Сначала 01.jpg, потом 01.png", {"new/1": b"01.jpg", "new/2": b"01.png"}),
])
def test_pictures_that_differ_only_in_extension_are_not_mixed_up(monkeypatch, text, found):
    stub_disk(monkeypatch, ["01.jpg", "01.png"])
    mentions = photo_source.Mentions()
    hidden(mentions, text + " https://disk.yandex.ru/d/AbCdE")
    view = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None)
    assert {name: data for name, data in view.photos.items() if name.startswith("new/")} == found
    assert view.info.get("missing", []) == ([] if "new/1" in found else ["снимок 1"])


def test_another_extension_does_not_stand_in_for_the_named_picture(monkeypatch):
    stub_disk(monkeypatch, ["01.jpg"])
    mentions = photo_source.Mentions()
    hidden(mentions, "Поставь 01.png https://disk.yandex.ru/d/AbCdE")
    view = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None)
    assert "new/1" not in view.photos and view.info["missing"] == ["снимок 1"]


def test_working_link_after_a_broken_one_is_used(monkeypatch):
    stub_disk(monkeypatch, ["a.jpg"])
    working = photo_source.listing

    def listing(link, **kw):
        if link.endswith("Broken"):
            raise SourceError("unavailable")
        return working(link, **kw)

    monkeypatch.setattr(photo_source, "listing", listing)
    mentions = photo_source.Mentions()
    hidden(mentions, "https://disk.yandex.ru/d/Broken")
    assert "error" in photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None).info
    hidden(mentions, "https://disk.yandex.ru/d/Working")
    view = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None)
    assert view.photos["new/1"] == b"a.jpg" and "не все ссылки" in view.info["error"]


@pytest.mark.parametrize("text", ["Поставь IMG_1234 (1).jpg", "Поставь IMG_1234 (1)"])
def test_a_copy_with_a_number_is_not_taken_for_the_original(monkeypatch, text):
    stub_disk(monkeypatch, ["IMG_1234.jpg", "IMG_1234 (1).jpg"])
    mentions = photo_source.Mentions()
    hidden(mentions, text + " https://disk.yandex.ru/d/AbCdE")
    assert photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None).photos["new/1"] == b"IMG_1234 (1).jpg"


@pytest.mark.parametrize(("text", "files", "first"), [
    ("Поставь белый фон.jpg", ["белый фон.jpg", "фон.jpg"], b"\xd0\xb1"),
    ("Поставь фон.jpg", ["белый фон.jpg", "фон.jpg"], b"\xd1\x84"),
    ("Поставь белый фон.jpg и фон.jpg", ["белый фон.jpg", "фон.jpg"], None),
    ("Вместо 01.png поставь 01.jpg", ["01.jpg"], None),
    ("Поставь IMG_1234 (ретушь).jpg", ["IMG_1234.jpg", "IMG_1234 (ретушь).jpg"], b"IMG_1234 ("),
    ("Поставь IMG_1234 (ретушь)", ["IMG_1234.jpg", "IMG_1234 (ретушь).jpg"], b"IMG_1234 ("),
    ("Поставь IMG_1234", ["IMG_1234.jpg", "IMG_1234 (ретушь).jpg"], b"IMG_1234.jpg"),
    ("Вместо IMG_1234 поставь IMG_1234 (ретушь)", ["IMG_1234.jpg", "IMG_1234 (ретушь).jpg"], None),
    ("Поставь IMG_1234", ["IMG_1234.jpg", "IMG_1234.png"], None),
    ("Поставь IMG_1234 (ретушь).jpg", ["IMG_1234.jpg"], None),
    ("Поставь IMG_1234.edit.jpg", ["IMG_1234.jpg"], None),
    ("Поставь IMG_1234.edit.jpg", ["IMG_1234.jpg", "IMG_1234.edit.jpg"], b"IMG_1234.edit"),
    ("Поставь IMG_1234. Потом фон.jpg", ["IMG_1234.jpg", "фон.jpg"], b"IMG_1234"),
    ("Поставь белый фон.jpg", ["фон.jpg"], None),
    ("Поставь фон.jpg", ["фон.jpg"], b"\xd1\x84"),
    ("Фон: фон.jpg", ["фон.jpg"], b"\xd1\x84"),
    ("Юля, вот IMG_1234.jpg", ["IMG_1234.jpg"], b"IMG_1234"),
    ("Поставь IMG_1234 (ретушь)", ["IMG_1234.jpg"], None),
    ("Поставь IMG_1234 2.jpg", ["IMG_1234.jpg"], None),
    ("Поставь IMG_1234 финал 2.jpg", ["IMG_1234.jpg"], None),
    ("Поставь IMG_1234 2.jpg", ["IMG_1234.jpg", "IMG_1234 2.jpg"], b"IMG_1234 2"),
    ("Поставь IMG_1234 вместо фон.jpg", ["IMG_1234.jpg", "фон.jpg"], b"IMG_1234"),
    ("Поставь IMG_1234 IMG_1235.jpg", ["IMG_1234.jpg", "IMG_1235.jpg"], b"IMG_1234"),
    ("Поставь IMG_1234.jpg фон.jpg", ["IMG_1234.jpg", "фон.jpg"], b"IMG_1234"),
    ("Поставь IMG_1234\u00a0(1).jpg", ["IMG_1234.jpg", "IMG_1234 (1).jpg"], b"IMG_1234 (1)"),
    ("Поставь IMG_1234  (1).jpg", ["IMG_1234.jpg", "IMG_1234 (1).jpg"], b"IMG_1234 (1)"),
    ("Поставь синий.jpg", ["сини\u0438\u0306.jpg", "a.jpg"], "синий.jpg".encode()),
    ("Поставь IMG_1234 на белом.jpg", ["IMG_1234.jpg"], None),
    ("Поставь IMG_1234 на белом.jpg", ["IMG_1234.jpg", "IMG_1234 на белом.jpg"], "IMG_1234 на".encode()),
    ("Замени IMG_1234 на белый.jpg", ["IMG_1234.jpg", "белый.jpg"], b"IMG_1234.jpg"),
    ("Поставь IMG_1234+1.jpg", ["IMG_1234.jpg"], None),
    ("Поставь IMG_1234.HEIC", ["IMG_1234.jpg"], None),
    ("Поставь IMG_1234.", ["IMG_1234.jpg"], b"IMG_1234"),
    ("Поставь «IMG_1234»!", ["IMG_1234.jpg"], b"IMG_1234"),
    ("Поставь ретушь IMG_1234.jpg", ["IMG_1234.jpg"], None),
    ("Поставь бежевый IMG_1234.jpg", ["IMG_1234.jpg"], b"IMG_1234"),
    ("Поставь IMG_1234.jpg", ["IMG_1234.jpg.webp"], None),
    ("Сделай 01.jpg главным", ["01.jpg"], b"01"),
    ("На обложку 01.jpg", ["01.jpg"], b"01"),
    ("Поставь „обложка лето.jpg“ на страницу", ["лето.jpg"], None),
    ("Поставь обложка лето.jpg", ["лето.jpg"], None),
    ("Поставь «фото лето.jpg»", ["лето.jpg"], None),
    ("Поставь «фото лето.jpg»", ["лето.jpg", "фото лето.jpg"], "фото лето".encode()),
    ("Поставь на обложку «лето.jpg»", ["лето.jpg"], "лето".encode()),
    ("Поставь IMG_1234 (главное фото)", ["IMG_1234.jpg"], b"IMG_1234.jpg"),
])
def test_a_name_with_spaces_or_a_missing_file_is_never_guessed(monkeypatch, text, files, first):
    stub_disk(monkeypatch, files)
    mentions = photo_source.Mentions()
    hidden(mentions, text + " https://disk.yandex.ru/d/AbCdE")
    view = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None)
    if first is None:
        assert "new/1" not in view.photos and "снимок 1" in view.info["missing"]
    else:
        assert view.photos["new/1"].startswith(first)


@pytest.mark.parametrize(("text", "told"), [("Замени все фото", True), ("Поставь a.jpg", False), ("Поставь b.jpg", True)])
def test_pictures_that_cannot_be_opened_are_not_dropped_silently(monkeypatch, text, told):
    data = {"_embedded": {"total": 3, "items": [
        {"type": "file", "name": "a.jpg", "file": "https://x/a", "mime_type": "image/jpeg"},
        {"type": "file", "name": "b.HEIC", "file": "https://x/b", "mime_type": "application/octet-stream"},
        {"type": "file", "name": "note.txt", "file": "https://x/n", "mime_type": "text/plain"}]}}
    monkeypatch.setattr(photo_source, "_resource", lambda *_: data)
    monkeypatch.setattr(photo_source, "fetch", lambda item, **_: item.name.encode())
    monkeypatch.setattr(photo_source, "convert", lambda name, raw, **_: photo_source.Photo(name, raw, raw))
    mentions = photo_source.Mentions()
    hidden(mentions, text + " https://disk.yandex.ru/d/AbCdE")
    error = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None).info.get("error", "")
    assert ("HEIC и подобные): 1." in error) is told


def test_plain_words_are_not_the_name_of_a_file(monkeypatch):
    stub_disk(monkeypatch, ["главное фото.jpg", "2.jpg", "3.jpg"])
    mentions = photo_source.Mentions()
    hidden(mentions, "Замени главное фото и добавь остальные из папки https://disk.yandex.ru/d/AbCdE")
    assert len(photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None).info["new"]) == 3


def test_link_to_one_file_keeps_brackets_of_its_name():
    mentions = photo_source.Mentions()
    hidden(mentions, "<https://disk.yandex.ru/d/abcde/(1).jpg> (вот https://disk.yandex.ru/d/fghij)")
    assert mentions.links == ["https://disk.yandex.ru/d/abcde/(1).jpg", "https://disk.yandex.ru/d/fghij"]


def test_contacts_in_a_page_title_are_masked():
    shown = {**SHOWN, "title": "Набор, звонить 8 999 123-45-67 или ivan@example.com"}
    title = photo_source.view("/catalog/x/", shown, photo_source.Mentions(), deadline=None).info["title"]
    assert title.startswith("Набор") and "123" not in title and "ivan" not in title


def test_a_page_with_a_photo_nobody_can_see_is_not_offered_for_changes():
    shown = {**SHOWN, "photos": [(10, b"a"), (11, b"")]}
    view = photo_source.view("/catalog/x/", shown, photo_source.Mentions(), deadline=None)
    assert not view.photos and not view.files and "координатору" in view.info["error"]


@pytest.mark.parametrize("path", ["79991234567", "8-999-123-45-67", "33612345678", "4111111111111111"])
def test_a_page_path_with_a_personal_number_is_left_to_the_mask(path):
    mentions = photo_source.Mentions()
    text = f"https://hollywool.ru/catalog/{path}/"
    assert hidden(mentions, text) == text and not mentions.pages


def test_a_broken_http_answer_is_unavailable(monkeypatch):
    def broken(*_, **__):
        raise http.client.BadStatusLine("x")

    monkeypatch.setattr(photo_source._OPENER, "open", broken)
    with pytest.raises(photo_source.SourceError) as caught:
        photo_source.listing("https://disk.yandex.ru/d/AbCdE")
    assert caught.value.kind == "unavailable"


def test_a_slow_drip_stops_at_the_deadline(monkeypatch):
    clock = iter(range(1000))
    monkeypatch.setattr(photo_source.time, "monotonic", lambda: next(clock))
    response = FakeResponse(body=b"")
    pieces = []
    response.read1 = lambda size: pieces.append(size) or b"x"
    with pytest.raises(photo_source.SourceError):
        photo_source.fetch(remote("a.jpg"), opener=lambda *_, **__: response, deadline=10)
    assert len(pieces) < 15


def test_view_shows_a_small_unnamed_folder_and_asks_about_a_big_one(monkeypatch):
    mentions = photo_source.Mentions()
    hidden(mentions, "https://disk.yandex.ru/d/AbCdE")
    stub_disk(monkeypatch, ["b.jpg", "a.jpg"])
    assert photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None).info["new"] == ["new/1", "new/2"]
    stub_disk(monkeypatch, [f"{n}.jpg" for n in range(13)])
    info = photo_source.view("/catalog/x/", SHOWN, mentions, deadline=None).info
    assert info["new"] == [] and "не названы" in info["error"]


def test_listing_looks_one_folder_deeper():
    def opener(url, *, timeout=None):
        path = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("path", ["/"])[0]
        name = {"/": "top", "/Фото": "inner"}[path]
        return json_response({"type": "dir", "_embedded": {"items": [
            {"type": "file", "name": name + ".jpg", "mime_type": "image/jpeg", "file": "https://x/" + name},
            {"type": "dir", "name": "Фото", "path": "/Фото"}]}})

    assert [item.name for item in photo_source.listing("https://disk.yandex.ru/d/AbCdE", opener=opener)] == [
        "top.jpg", "inner.jpg"]


def test_connection_lost_during_the_stream_is_unavailable():
    response = FakeResponse(body=b"data")
    response.read1 = lambda *_: (_ for _ in ()).throw(ConnectionResetError())
    with pytest.raises(photo_source.SourceError) as caught:
        photo_source.fetch(remote("a.jpg"), opener=lambda *_, **__: response)
    assert caught.value.kind == "unavailable"


def test_offered_pictures_need_no_page_and_follow_the_thread_numbers(monkeypatch):
    stub_disk(monkeypatch, ["a.jpg", "IMG_200.jpg", "IMG_100.jpg"])
    mentions = photo_source.Mentions()
    hidden(mentions, "IMG_100 IMG_200 https://disk.yandex.ru/d/AbCdE")
    photos, files, info = photo_source.offered(mentions, deadline=None)
    assert photos == {"new/1": b"IMG_100.jpg", "new/2": b"IMG_200.jpg"} and info["new"] == ["new/1", "new/2"]
    assert files == {"new/1": b"sIMG_100.jpg", "new/2": b"sIMG_200.jpg"}
    bare = photo_source.Mentions()
    hidden(bare, "сделай красиво")
    assert photo_source.offered(bare, deadline=None) == ({}, {}, {})
    monkeypatch.setattr(photo_source, "listing", lambda *_, **__: (_ for _ in ()).throw(photo_source.SourceError("link")))
    photos, files, info = photo_source.offered(mentions, deadline=None)
    assert not photos and "открытая ссылка" in info["error"] and "missing" not in info
