import unittest

from travian.automations.dead_farm import parse_outgoing_scout_targets


def table(cls, headline):
    return f'<table class="troop_details {cls}"><thead><tr><td class="troopHeadline"><a href="#">{headline}</a></td></tr></thead></table>'


class OutgoingScoutParseTests(unittest.TestCase):
    def test_only_outgoing_scouts_with_coordinates_are_returned(self):
        html = (
            table("outSpy", "到 Natars 87|100 偵察")
            + table("outSpy", "到 Natars &#x202d;&minus;&#x202d;5&#x202c;|&#x202d;9&#x202c; 偵察")
            + table("outSpy", "到 Utica 偵察")
            + table("inReturn", "由 Natars 65|107 歸來")
        )
        self.assertEqual(parse_outgoing_scout_targets(html), {(87, 100), (-5, 9)})


if __name__ == "__main__":
    unittest.main()
