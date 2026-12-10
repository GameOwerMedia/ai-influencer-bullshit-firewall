"""fetch_one end to end with yt-dlp replaced by a canned metadata dict: no network, no media tools."""
import json
from types import SimpleNamespace

import pytest

META = {
    "title": "Video by acme.studio",
    "uploader_id": "1234567",
    "uploader": "Acme Studio",
    "description": 'Comment "MOTION" and I\'ll DM you the repo.',
    "comment_count": 3,
    "comments": [
        {"author": "fan", "author_id": "999", "like_count": 50, "text": "is it acme-fictional/motion-core?"},
        {"author": "acme.studio", "author_id": "1234567", "like_count": 1,
         "text": "here: https://github.com/acme-fictional/acme-motion-demo"},
        {"author": "other", "author_id": "555", "like_count": 2, "text": "npx -y acme-motion-demo@latest"},
    ],
    "entries": [
        {"thumbnails": [{"url": "https://example.com/s1-small.jpg", "width": 10, "height": 10},
                        {"url": "https://example.com/s1-big.jpg", "width": 100, "height": 100}]},
        {"thumbnail": "https://example.com/s2.jpg"},
    ],
}


def args(**kw):
    base = dict(refresh=False, no_ocr=True, no_transcript=True, max_frames=18, max_height=720, whisper="small",
                ocr_fps=1.0, ocr_cap=150, max_video_slides=10, keep_video=False)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def offline(aibf, monkeypatch):
    calls = {"meta": 0, "downloads": []}

    def fake_meta(url, comments=True):
        calls["meta"] += 1
        return json.loads(json.dumps(META)), ""

    def fake_download(url, dest):
        calls["downloads"].append(url)
        dest.write_bytes(b"jpg")
        return True

    monkeypatch.setattr(aibf, "ytdlp_json", fake_meta)
    monkeypatch.setattr(aibf, "download", fake_download)
    monkeypatch.setattr(aibf, "make_sheets", lambda files, d, prefix: [])
    return calls


def test_carousel_item(aibf, offline):
    s = aibf.fetch_one("https://www.instagram.com/p/AAA111/?img_index=2&igsh=zz", args())
    d = aibf.home() / "items" / "instagram-AAA111"
    assert s["reachable"] and s["kind"] == "carousel" and s["slides"] == 2
    assert s["account"] == "acme.studio"          # readable handle from the title, not the numeric id
    assert s["focus_slide"] == 2
    assert offline["downloads"] == ["https://example.com/s1-big.jpg", "https://example.com/s2.jpg"]
    assert s["slide_files"] == ["slides/s01.jpg", "slides/s02.jpg"]
    comments = (d / "comments.txt").read_text(encoding="utf-8").splitlines()
    assert comments[0].startswith("[AUTHOR] acme.studio")   # author replies first, then by likes
    assert comments[1].startswith("fan (50)")
    sg = s["signals"]
    assert sg["github"] == ["acme-fictional/acme-motion-demo"]
    assert sg["owner_repo_candidates"] == ["acme-fictional/motion-core"]
    assert sg["installs"] == ["acme-motion-demo@latest"]
    assert 'Comment "MOTION' in sg["bait"]
    assert json.loads((d / "summary.json").read_text(encoding="utf-8"))["id"] == "instagram-AAA111"


def test_second_fetch_comes_from_cache(aibf, offline):
    aibf.fetch_one("https://instagram.com/p/AAA111/", args())
    s = aibf.fetch_one("https://instagram.com/p/AAA111/?utm_source=x", args())
    assert s["cached"] is True and offline["meta"] == 1
    aibf.fetch_one("https://instagram.com/p/AAA111/", args(refresh=True))
    assert offline["meta"] == 2


def test_prior_verdict_is_attached(aibf, offline, tmp_path):
    f = tmp_path / "v.json"
    f.write_text(json.dumps([{"url": "https://instagram.com/p/BBB222/", "verdict": "REAL", "finding": "fixture"}]),
                 encoding="utf-8")
    aibf.main(["ledger", "add", str(f)])
    s = aibf.fetch_one("https://www.instagram.com/p/BBB222/", args())
    assert s["prior_verdict"]["verdict"] == "REAL"


def test_account_handle_is_stored_without_at(aibf, offline, monkeypatch):
    meta = {**json.loads(json.dumps(META)), "title": "A video", "uploader_id": "@acme.channel", "entries": None,
            "formats": [{"vcodec": "h264"}]}
    monkeypatch.setattr(aibf, "ytdlp_json", lambda url, comments=True: (meta, ""))
    monkeypatch.setattr(aibf, "get_video", lambda *a, **k: None)
    s = aibf.fetch_one("https://www.youtube.com/watch?v=abcDEF12345", args())
    assert s["account"] == "acme.channel"
    assert s["id"] == "youtube-abcDEF12345"
    assert "video download failed; judging on caption and comments only" in s["notes"]


def test_unreachable_item(aibf, monkeypatch):
    monkeypatch.setattr(aibf, "ytdlp_json", lambda url, comments=True: (None, "login required"))
    s = aibf.fetch_one("https://www.instagram.com/p/CCC333/", args())
    assert s["reachable"] is False
    assert s["notes"] == ["yt-dlp: login required"]


def test_missing_tools_are_named_not_fatal(aibf, offline, monkeypatch):
    monkeypatch.setattr(aibf, "have_module", lambda name: False)
    monkeypatch.setattr(aibf, "which", lambda name: None)
    s = aibf.fetch_one("https://www.instagram.com/p/DDD444/", args(no_ocr=False, no_transcript=False))
    assert any("ffmpeg" in n for n in s["notes"])
    assert any("rapidocr" in n for n in s["notes"])
    assert any("faster-whisper" in n for n in s["notes"])


def test_batch_markdown(aibf, offline):
    s = aibf.fetch_one("https://www.instagram.com/p/AAA111/?img_index=2", args())
    md = "\n".join(aibf.batch_markdown([s, {"input": "https://example.com/x", "error": "boom"}], "STAMP",
                                      {"acme.studio": "BULLSHIT 1"}))
    assert "## 1. instagram-AAA111 (instagram, carousel) @acme.studio" in md
    assert "(focus slide 2)" in md
    assert "- account history: BULLSHIT 1" in md
    assert "- github: acme-fictional/acme-motion-demo" in md
    assert "## 2. ERROR https://example.com/x" in md
