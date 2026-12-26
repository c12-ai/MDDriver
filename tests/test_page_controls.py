"""Keep the typed DOM lookups consistent with the HTML actually served."""
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = ROOT / "mddriver" / "static"
E350 = PAGES.parent / "e350" / "static"


class Page(HTMLParser):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.elements: dict[str, str] = {}
        self.feed(path.read_text(encoding="utf-8"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if element_id := dict(attrs).get("id"):
            self.elements[element_id] = tag


class PageControlTests(unittest.TestCase):
    def test_named_controls_match_declared_element_types(self):
        definitions = (ROOT / "types" / "controls.d.ts").read_text(encoding="utf-8")
        pages = {
            "Robot": PAGES / "index.html",
            "Task": PAGES / "tasks.html",
            "Tool": E350 / "panel.html",
            "History": E350 / "history.html",
            "Preview": PAGES / "preview.html",
        }
        tags = {"Anchor": "a", "TableSection": "tbody"}
        for name, path in pages.items():
            elements = Page(path).elements
            prefix = "e350-" if name == "Tool" else ""
            block = definitions.split(f"export type {name}Control", 1)[1].split(";", 1)[0]
            groups = re.findall(r"Id extends ([^?]+)\? HTML(\w+)Element :", block)
            self.assertTrue(groups, name)
            for alternatives, kind in groups:
                for key in re.findall(r"'([^']+)'", alternatives):
                    with self.subTest(page=name, key=key):
                        self.assertEqual(elements.get(prefix + key), tags.get(kind, kind.lower()))
