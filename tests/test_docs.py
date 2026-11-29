"""The translated front pages keep the structure and the commands of README.md."""
import importlib.util
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_spec = importlib.util.spec_from_file_location("pal_release", os.path.join(REPO, "release", "release.py"))
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)


def _read(name):
    with open(os.path.join(REPO, name), encoding="utf-8") as fh:
        return fh.read()


def _shape(text):
    """What a translation must not change: commands, link targets, code names, table and list layout."""
    lines = text.splitlines()
    return {
        "headings": [line.split(" ", 1)[0] for line in lines if re.match(r"#{1,6} ", line)],
        "code blocks": re.findall(r"```bash\n(.*?)```", text, re.S),
        "link targets": sorted(set(t for t in re.findall(r"\]\(([^)]+)\)", text) if not re.match(r"README(\.\w+)?\.md$", t))),
        "table rows": [line.count("|") - line.count("\\|") for line in lines if line.startswith("|")],
        "list items": sum(1 for line in lines if re.match(r"(- |\d+\. )", line)),
        "code names": sorted(set(re.findall(r"`([^`\n]+)`", re.sub(r"```.*?```", "", text, flags=re.S)))),
    }


class FrontPages(unittest.TestCase):
    def setUp(self):
        self.pages = {name: _read(name) for name in release.FRONT_PAGES}

    def test_every_front_page_exists_and_links_the_others(self):
        self.assertEqual("README.md", next(iter(release.FRONT_PAGES)))
        for name, text in self.pages.items():
            bar = text.splitlines()[2]
            for other in list(self.pages) + ["README.it.md"]:
                if other != name:
                    self.assertIn("](%s)" % other, bar, "%s: the language bar has no link to %s" % (name, other))
            self.assertNotIn("](%s)" % name, bar, "%s links itself in the language bar" % name)
        self.assertIn("](README.md)", _read("README.it.md").splitlines()[2])

    def test_translations_keep_the_structure_of_the_english_page(self):
        english = _shape(self.pages["README.md"])
        for name, text in self.pages.items():
            shape = _shape(text)
            for part, expected in english.items():
                self.assertEqual(expected, shape[part], "%s differs from README.md in its %s" % (name, part))

    def test_generated_block_is_the_same_release_everywhere(self):
        def block(text):
            return text[text.index(release.BEGIN):text.index(release.END)]
        commit = re.search(r"`([0-9a-f]{40})`", block(self.pages["README.md"])).group(1)
        for name, text in self.pages.items():
            self.assertEqual(1, text.count(release.BEGIN), name)
            self.assertIn("`%s`" % commit, block(text), "%s shows another release" % name)
            self.assertEqual(3, block(text).count(commit), name)

    def test_no_em_dash(self):
        for name in list(self.pages) + ["README.it.md"]:
            self.assertNotIn(chr(0x2014), _read(name), name)


if __name__ == "__main__":
    unittest.main()
