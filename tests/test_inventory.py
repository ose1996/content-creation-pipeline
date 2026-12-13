"""Recording Inventory: one row per Drive file ID, states from production's own records, no recording contents."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import inventory as inv  # noqa: E402


def row(**props):
    """A Notion page as the API returns it, for the properties the inventory reads."""
    p = {}
    for k, v in props.items():
        if k in ("Recording",):
            p[k] = {"type": "title", "title": [{"plain_text": v}]}
        elif k in ("Drive file ID", "Notes"):
            p[k] = {"type": "rich_text", "rich_text": [{"plain_text": v}]}
        elif k in ("Current folder", "Intake lane", "Recording state"):
            p[k] = {"type": "select", "select": {"name": v}}
        elif k == "Post drafts":
            p[k] = {"type": "relation", "relation": [{"id": x} for x in v]}
        elif k == "Drive file":
            p[k] = {"type": "url", "url": v}
        elif k == "Uploaded to Drive":
            p[k] = {"type": "date", "date": {"start": v}}
    return {"id": "row1", "properties": p}


CARD = "https://app.notion.com/p/4339a9fc328e81438d10cbd947bb851b"
F = {"id": "1HczkyrXHQCoTffRDXWq16bcR19pazyge", "name": "RPReplay_Final1797004286.mp4", "size": 5,
     "folder": "Voiceover / Processed", "lane": "Voiceover", "top": False, "uploaded": "2026-12-11T17:00:59Z"}


class InventoryTest(unittest.TestCase):
    def want(self, state="Plan pending", note="Plan v1 on the card."):
        return {"file": F, "state": state, "links": [CARD], "note": note}

    def existing(self, **over):
        base = dict(Recording=F["name"], **{"Drive file ID": F["id"], "Current folder": F["folder"],
                                             "Intake lane": "Voiceover", "Recording state": "Plan pending",
                                             "Notes": "Plan v1 on the card.",
                                             "Post drafts": ["4339a9fc-328e-8143-8d10-cbd947bb851b"],
                                             "Drive file": f"https://drive.google.com/file/d/{F['id']}/view?usp=drivesdk",
                                             "Uploaded to Drive": "2026-12-11T17:00:59Z"})
        base.update(over)
        return row(**base)

    def test_rerun_with_nothing_new_writes_nothing(self):
        ex = self.existing()
        self.assertFalse(inv.changed(ex, inv.row_props(self.want(), ex)))

    def test_a_move_or_state_change_updates_the_same_row(self):
        ex = self.existing(**{"Current folder": "OseFit Voiceover", "Recording state": "Available"})
        p = inv.row_props(self.want(), ex)
        self.assertTrue(inv.changed(ex, p))
        self.assertEqual(p["Current folder"]["select"]["name"], "Voiceover / Processed")
        self.assertNotIn("Drive file", p)  # the original link is kept as written
        self.assertNotIn("Uploaded to Drive", p)

    def test_links_are_never_dropped(self):
        ex = self.existing(**{"Post drafts": ["aaaa"]})
        ids = {x["id"] for x in inv.row_props(self.want(), ex)["Post drafts"]["relation"]}
        self.assertEqual(ids, {"aaaa", "4339a9fc328e81438d10cbd947bb851b"})

    def test_notes_never_carry_the_recordings_words(self):
        self.assertEqual(inv.quiet('footage runs out for "these for my back" (19.1–35.0 s)'),
                         "footage runs out for (lines) (19.1–35.0 s)")

    def test_talking_head_names_as_received(self):
        self.assertEqual(inv.source_name("drive_2026-12-09_232226_IMG_0253.MOV"), "IMG_0253.MOV")

    def test_review_state_needs_the_same_version(self):
        self.assertEqual(inv.review_state({"script_version": 2, "review": "Approved"}, 2), "Private render approved")
        self.assertEqual(inv.review_state({"script_version": 3, "review": "Approved"}, 2), "Plan pending")
        self.assertEqual(inv.review_state({"script_version": 2, "review": "Changes requested"}, 2), "Changes requested")

    def test_voiceover_rows(self):
        cards = lambda url: {"script_version": 1, "review": "Pending"}  # noqa: E731
        takes = {"vo_1": {"original": F["name"], "drive_id": F["id"], "status": "posted", "version": 1,
                          "received": "2026-12-11T17:15:41+00:00", "plan": {"hash": "abc"},
                          "match": {"card": CARD, "card_title": "Pull-Ups", "by": "named on the card"}}}
        st, links, note = inv.voiceover_state({}, F, takes, cards)
        self.assertEqual((st, links), ("Plan pending", [CARD]))
        st, _, _ = inv.voiceover_state({}, dict(F, top=True), takes, cards)
        self.assertEqual(st, "Available")
        takes["vo_1"].update(status="blocked", plan={"blockers": ['footage runs out for "my words"']})
        st, _, note = inv.voiceover_state({}, F, takes, cards)
        self.assertEqual(st, "Held")
        self.assertNotIn("my words", note)


if __name__ == "__main__":
    unittest.main()
