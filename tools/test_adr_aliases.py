"""Every ORG-NNN ADR exposes its own id as a frontmatter alias (T-5876).

Short-form wikilinks such as [[ORG-080]] resolve through the `aliases:` key, so
an ADR without it leaves those links dangling.
"""
import re
import unittest
from pathlib import Path

ADR_DIR = Path(__file__).resolve().parent.parent / "architecture" / "adr"
NAME_RE = re.compile(r"^(ORG-\d{3})-.*\.md$")


def frontmatter(text: str) -> str:
    if not text.startswith("---\n"):
        return ""
    end = text.find("\n---", 4)
    return text[4:end] if end != -1 else ""


class AdrAliasTest(unittest.TestCase):
    def test_every_org_adr_aliases_its_id(self):
        adrs = [p for p in sorted(ADR_DIR.glob("ORG-*.md")) if NAME_RE.match(p.name)]
        self.assertGreater(len(adrs), 50)
        missing = []
        for p in adrs:
            adr_id = NAME_RE.match(p.name).group(1)
            m = re.search(r"^aliases:\s*\[([^\]]*)\]", frontmatter(p.read_text()), re.M)
            aliases = [a.strip().strip("'\"") for a in m.group(1).split(",")] if m else []
            if adr_id not in aliases:
                missing.append(p.name)
        self.assertEqual(missing, [], f"ADRs lacking their id in aliases: {missing}")


if __name__ == "__main__":
    unittest.main()
