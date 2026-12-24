"""Offline identity regressions. No database or source discovery is needed."""
from pathlib import Path
import unittest
from unittest.mock import patch

# Standalone gate: isolate before any product imports. Discovery in a larger
# test process must not replace its environment or install a global audit hook.
if __name__ == "__main__":
    import os
    import sys

    sys.path.extend([str(Path(sys.prefix) / "Lib" / "site-packages"), str(Path(__file__).resolve().parents[1])])
    for key in list(os.environ):
        if key.upper() not in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR"):
            del os.environ[key]
    os.environ["USERPROFILE"] = str(Path(__file__).parent / "__no_home__")
    os.environ["PYDANTIC_DISABLE_PLUGINS"] = "__all__"

    def block_external(event, args):
        if (event.startswith(("socket.", "subprocess.", "os.system", "os.startfile", "os.spawn", "os.exec",
                              "os.walk", "pathlib.Path.rglob", "os.mkdir", "os.remove", "os.rename"))
                or event == "sqlite3.connect" and args[0] != ":memory:"
                or event == "open" and args[2] & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC)):
            raise AssertionError(event)

    sys.addaudithook(block_external)

from backend.work_ledger import engine
from backend.work_ledger.catalog import PENDING, load_catalog


class OrderScopeTests(unittest.TestCase):
    def check(self, titles, headings, structured=None):
        catalog = load_catalog(Path(__file__).parent / "__no_catalog__")
        self.assertTrue(catalog.shipped)
        tasks, events, turns = {}, [], {}
        for i, (title, text) in enumerate(zip(titles, headings, strict=True)):
            tid = f"codex:{i}"
            day = "2026-12-17" if i == 0 else "2026-12-18"
            ts = day + "T08:00:00Z"
            tasks[tid] = dict(task_id=tid, title=title, agent_id="codex", started_at=ts,
                              project_name=structured[i] if structured else "")
            if text:
                turns[tid] = [dict(ts=ts, text=text, paths=[], locator=f"test:{i}")]
            events.append(dict(event_id=f"e{i}", task_id=tid, agent_id="codex", account_id="virtual",
                               occurred_at=ts, local_date=day, local_hour=8, input_uncached=11, cache_read=7,
                               cache_write=3, output_total=5, reasoning_tokens=2, total_tokens=26, cost_usd=5e-6,
                               reported_cost_usd=None, cost_source="rate_card", pricing_tier="standard",
                               duration_ms=1000, turn_index=None))
        snapshot = dict(tasks_by_id=tasks, events=events, accounts_by_id={}, unified_turns=turns,
                        snapshot_as_of_utc="2026-12-18T10:00:00Z", timezone="UTC")
        with patch.object(engine, "load_raw_snapshot", side_effect=AssertionError), \
             patch.object(engine, "extract_sources", side_effect=AssertionError):
            result = engine.run_work_ledger(raw_snapshot=snapshot, catalog=catalog)
        segs = result["segments"]
        self.assertEqual(sorted(e for s in segs for e in s["event_ids"]), sorted(e["event_id"] for e in events))
        self.assertEqual(sum(s["total_tokens"] for s in segs), 26 * len(events))
        for name in ("total_equiv_micro", "total_api_cash_micro", "total_configured_cash_micro"):
            self.assertEqual(result["totals"][name], 5 * len(events))
        return [s["work_id"] for s in sorted(segs, key=lambda s: s["first_event_id"])]

    def test_suffix_project_before_and_after_renaming(self):
        for suffix in ("项目", "园区", "基地", "电站", "公司", "厂", "矿"):
            heads = [p + suffix + " 工单 QA-F7-901 核对船期" for p in ("镜湖", "镜湖", "南庭", "镜湖二期")]
            original = self.check(heads, heads)
            self.assertTrue(all(k.startswith("ticket:") for k in original))
            self.assertEqual(original[0], original[1])
            self.assertEqual(len(set(original)), 3)
            changed = ["日常专题 · " + h.replace(" 工单", "工单") for h in heads]
            for titles in (changed, [heads[0], *changed[1:]], ["核对船期"] * 4):
                self.assertEqual(self.check(titles, heads), original)
            self.assertEqual(self.check(changed, [""] * 4), original)

    def test_conflict_requires_review_but_valid_followup_stays_grouped(self):
        head = "镜湖园区 工单 QA-F7-901 核对月报"
        names = [head, head.replace("镜湖", "南庭"), head + " #2", head.replace("901", "902"), head]
        keys = self.check(names, [head] * 5)
        self.assertEqual(keys[1:4], [PENDING] * 3)
        self.assertTrue(keys[0].startswith("ticket:"))
        self.assertEqual(keys[0], keys[4])

    def test_nearby_site_phases_and_compound_names(self):
        for names in (("南庭项目一期", "南庭项目二期"), ("桥东矿业公司", "桥东矿山公司"),
                      ("下沙园区东区", "下沙园区西区"), ("云山项目一期A区", "云山项目一期B区"),
                      ("青岚基地北区", "青岚基地南区"), ("南山-1园区", "南山-2园区"),
                      ("QH_1电站", "QH_2电站")):
            heads = [p + " 工单 QA-F7-901" for p in (names[0], names[1], names[0])]
            changed = ["日常专题 · " + h.replace(" 工单", "工单") for h in heads]
            keys = self.check(changed, heads)
            self.assertEqual(self.check(heads, heads), keys)
            self.assertEqual(self.check(["核对月报"] * 3, heads), keys)
            self.assertTrue(all(k.startswith("ticket:") for k in keys))
            self.assertEqual(keys[0], keys[2])
            self.assertNotEqual(keys[0], keys[1])

    def test_site_qualifiers_in_parentheses_and_separate_tokens(self):
        for left, right in (("林江园区（东区）", "林江园区（西区）"), ("下沙（一期）项目", "下沙（二期）项目"),
                            ("下沙园区 东区", "下沙园区 西区"), ("北郊基地 一期 A 区", "北郊基地 一期 B 区"),
                            ("林江园区(一期 A 区)", "林江园区(一期 B 区)")):
            for label in ("", "项目："):
                heads = [label + p + " 工单 QA-F7-901 核对进度" for p in (left, right, left)]
                titles = ["日常专题 · " + h.partition(" 工单")[0].replace(" ", "") + "工单" + h.partition(" 工单")[2] for h in heads]
                keys = self.check(heads, heads)
                self.assertTrue(all(k.startswith("ticket:") for k in keys))
                self.assertEqual(keys[0], keys[2])
                self.assertNotEqual(keys[0], keys[1])
                self.assertEqual(keys, self.check(titles, heads))
                self.assertEqual(keys, self.check(["核对进度"] * 3, heads))

    def test_plain_descriptions_are_not_site_qualifiers(self):
        labels = ["工单 QA-F7-901 项目：镜湖 " + desc for desc in
                  ("核对船期", "复核日期", "核对月报船期", "核对生产线", "documentation", "验收", "继续", "处理数据")]
        keys = self.check(labels, labels)
        self.assertEqual(len(set(keys)), 1)
        self.assertTrue(keys[0].startswith("ticket:"))

    def test_similar_explicit_projects_and_full_suffixes(self):
        texts = ["项目：镜湖" + p + " 工单 QA-F7-901" + ext for p, ext in
                 [("一期", ".21"), ("一期", ".22"), ("二期", ".21"), ("一期", "/21"), ("一期", ".21")]]
        keys = self.check(texts, texts)
        self.assertTrue(all(k.startswith("ticket:") for k in keys))
        self.assertEqual(len(set(keys)), 4)
        self.assertEqual(keys[0], keys[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
