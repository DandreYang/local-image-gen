"""Local planning semantics; never contacts a provider."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studio"))
from job import brief


class BriefContractTests(unittest.TestCase):
    def test_explicit_candidate_count_is_not_a_style_or_series_count(self):
        card = brief("城市海报，3张候选", provider="grok")
        self.assertEqual(card["mode"], "candidates")
        self.assertEqual(len(card["jobs"]), 3)
        self.assertEqual(len({job["draft"] for job in card["jobs"]}), 1)
        self.assertEqual(len(brief("城市海报", candidate_count=4)["jobs"]), 4)
        self.assertFalse(brief("海报", candidate_count=25)["success"])
        self.assertFalse(brief("海报", candidate_count=True)["success"])

    def test_page_request_is_deferred_without_silent_candidates(self):
        card = brief("做3页产品介绍，不要人物", images=["images/layout.png"])
        self.assertFalse(card["success"])
        self.assertEqual(card["code"], "PAGE_MODE_DEFERRED")
        self.assertEqual(card["jobs"], [])
        self.assertIn("分开", card["error"])

    def test_no_people_wins_over_identity_and_series_defaults(self):
        card = brief("一套三张城市海报，不要人物", images=["images/person.png"], reference_roles=["identity"])
        for job in card["jobs"]:
            self.assertNotIn("必须入画", job["draft"])
            self.assertNotIn("锁住同一张脸", job["draft"])
            self.assertIn("无人物", job["draft"])

    def test_style_and_layout_do_not_force_people(self):
        card = brief("城市海报", images=["a.png", "b.png"], reference_roles=["style", "layout"])
        job = card["jobs"][0]
        self.assertEqual(job["reference_roles"], ["style", "layout"])
        self.assertEqual(job["images"], ["a.png", "b.png"])
        self.assertNotIn("必须入画", job["draft"])
        self.assertIn("构图", job["draft"])
        auto = brief("产品海报", images=["a.png"])["jobs"][0]
        self.assertEqual(auto["reference_roles"], ["auto"])
        self.assertNotIn("锁住同一张脸", auto["draft"])

    def test_portrait_context_and_identity_role_can_lock_identity(self):
        portrait = brief("保留她的人脸做商务肖像", images=["a.png"])
        identity = brief("做海报", images=["a.png"], reference_roles=["identity"])
        for card in (portrait, identity):
            self.assertIn("同一张脸", card["jobs"][0]["draft"])
        self.assertFalse(brief("海报", images=["a.png"], reference_roles=["invalid"])["success"])
        self.assertFalse(brief("海报", images=["a.png"], reference_roles=["style", "layout"])["success"])

    def test_templates_cannot_force_identity_from_layout_refs(self):
        for template in ("xiaohongshu", "portrait", "lookbook", "sketch", "period", "edit"):
            card = brief("城市封面", template_id=template, images=["layout.png"], reference_roles=["layout"])
            draft = card["jobs"][0]["draft"]
            for forbidden in ("必须入画", "锁脸", "锁住参考图的脸", "身份还要认得", "中央全身"):
                self.assertNotIn(forbidden, draft, (template, draft))
            no_people = brief("城市封面，不要出现人物", template_id=template, images=["face.png"], reference_roles=["identity"])
            self.assertIn("无人物：", no_people["jobs"][0]["draft"])
            self.assertNotIn("锁住同一张脸", no_people["jobs"][0]["draft"])
        drone = brief("无人机跟拍人像", images=["face.png"], reference_roles=["identity"])
        self.assertNotIn("无人物：", drone["jobs"][0]["draft"])

    def test_chinese_candidate_count_consumes_the_entire_number(self):
        self.assertEqual(len(brief("二十四张候选")["jobs"]), 24)
        self.assertEqual(len(brief("十二个候选")["jobs"]), 12)
        for text in ("二十五张候选", "一百张候选", "2.5个候选"):
            self.assertFalse(brief(text)["success"], text)


if __name__ == "__main__":
    unittest.main()
