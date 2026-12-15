"""Check delivery paths in the exported offline guide."""
import json
from pathlib import Path
from html.parser import HTMLParser

from app import __version__


def test_delivery_paths():
    root = Path(__file__).resolve().parents[2]
    ui = root / "app/web/guide.html"
    doc = ui.read_text(encoding="utf8")
    assert f"v{__version__}" in doc
    assert json.loads((root / "release/version.json").read_text(encoding="utf8"))["version"] == __version__
    paths = set()

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for key, url in attrs:
                if key in {"src", "poster"} and url and url.startswith("/web/"):
                    assert ".." not in url
                    assert (root / "app" / url.lstrip("/")).is_file(), url
                    if tag == "source":
                        paths.add(url)

    Parser().feed(doc)
    assert len(paths) == 12
    assert all(n.endswith(".mp4") for n in paths)
