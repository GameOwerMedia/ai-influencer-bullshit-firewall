import pytest


def test_split_glued_links_and_trailing_punctuation(aibf):
    text = ("look https://www.instagram.com/p/AAA111/?img_index=2&igsh=zz"
            "=https://x.com/acme/status/123/video/1, and https://youtu.be/abcDEF12345. "
            "again https://youtu.be/abcDEF12345.")
    assert aibf.split_urls(text) == [
        "https://www.instagram.com/p/AAA111/?img_index=2&igsh=zz=",
        "https://x.com/acme/status/123/video/1",
        "https://youtu.be/abcDEF12345",
    ]


def test_no_links(aibf):
    assert aibf.split_urls("comment MOTION for the guide") == []


def test_instagram_focus_slide_and_tracking_dropped(aibf):
    url, hints = aibf.normalize("https://www.instagram.com/p/AAA111/?img_index=3&igsh=zz&utm_source=ig_web")
    assert url == "https://instagram.com/p/AAA111/"
    assert hints == {"focus_slide": 3}


def test_bad_img_index_is_ignored(aibf):
    url, hints = aibf.normalize("https://instagram.com/p/AAA111/?img_index=abc")
    assert url == "https://instagram.com/p/AAA111/" and hints == {}


def test_youtube_keeps_meaningful_params_only(aibf):
    url, _ = aibf.normalize("https://m.youtube.com/watch?si=track&t=42&v=abcDEF12345&feature=share")
    assert url == "https://youtube.com/watch/?t=42&v=abcDEF12345"


@pytest.mark.parametrize("param", sorted({"v", "t", "list", "story_fbid", "id", "fbid"}))
def test_every_kept_param_survives(aibf, param):
    url, _ = aibf.normalize(f"https://facebook.com/permalink.php?{param}=1&fbclid=xyz")
    assert url.endswith(f"?{param}=1")


def test_tiktok_keeps_www_and_video_id(aibf):
    url, _ = aibf.normalize("https://tiktok.com/@acme/video/7234567890123456789?is_from_webapp=1")
    assert url == "https://www.tiktok.com/@acme/video/7234567890123456789/"
    assert aibf.item_id(url) == "tiktok-7234567890123456789"


def test_x_media_suffix_points_at_the_post(aibf):
    url, _ = aibf.normalize("https://x.com/acme/status/123456/photo/2")
    assert url == "https://x.com/acme/status/123456/"
    assert aibf.item_id(url) == "x-123456"


def test_same_post_two_spellings_same_key(aibf):
    a, _ = aibf.normalize("https://www.instagram.com/reel/XYZ/?utm_source=a")
    b, _ = aibf.normalize("http://instagram.com/reel/XYZ")
    assert a == b


@pytest.mark.parametrize("url,expected", [
    ("https://instagram.com/reel/XYZ/", "instagram-XYZ"),
    ("https://youtube.com/shorts/abcDEF12345/", "youtube-abcDEF12345"),
    ("https://youtube.com/watch/?v=abcDEF12345", "youtube-abcDEF12345"),
    ("https://youtu.be/abcDEF12345/", "youtube-abcDEF12345"),
    ("https://facebook.com/share/r/AbC123/", "facebook-AbC123"),
])
def test_item_id(aibf, url, expected):
    assert aibf.item_id(url) == expected


def test_item_id_falls_back_to_stable_hash(aibf):
    a = aibf.item_id("https://example.com/some/page/")
    assert a.startswith("web-") and len(a) == len("web-") + 10
    assert a == aibf.item_id("https://example.com/some/page/")


@pytest.mark.parametrize("url,name", [
    ("https://instagram.com/p/A/", "instagram"), ("https://www.tiktok.com/@a/video/1/", "tiktok"),
    ("https://youtu.be/x/", "youtube"), ("https://fb.watch/x/", "facebook"), ("https://x.com/a/status/1/", "x"),
    ("https://twitter.com/a/status/1/", "x"), ("https://linkedin.com/posts/a/", "linkedin"),
    ("https://threads.net/@a/post/1/", "threads"), ("https://reddit.com/r/a/", "reddit"),
    ("https://github.com/a/b/", "github"), ("https://example.com/", "web"),
])
def test_platform(aibf, url, name):
    assert aibf.platform(url) == name


@pytest.mark.parametrize("raw", [
    "https://www.instagram.com/p/AAA111/?igsh=zz",
    "https://tiktok.com/@acme/video/7234567890123456789",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=zz",
    "https://youtube.com/shorts/abcdefghijk",
    "https://x.com/acme/status/1234567890/video/1",
    "https://www.facebook.com/reel/123456",
])
def test_normalized_urls_still_match_a_yt_dlp_extractor(aibf, raw):
    """Optional: only runs when yt-dlp is installed. Checks the URL pattern offline."""
    extractor = pytest.importorskip("yt_dlp.extractor")
    url, _ = aibf.normalize(raw)
    matches = [ie.ie_key() for ie in extractor.gen_extractor_classes()
               if ie.ie_key() != "Generic" and ie.suitable(url)]
    assert matches, f"no yt-dlp extractor for {url}"
