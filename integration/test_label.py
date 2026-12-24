import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from ledger.demo import ROOT
from ledger.label import (
    RULE_VERSION,
    SAMPLE,
    build_queue,
    compare,
    create_app,
    interval,
    load,
    score,
    suspect,
)


def report():
    return json.loads((ROOT / "study-2025.json").read_text(encoding="utf-8"))


def invented(data):
    """Row details without the archives: a distinct price per row, so none is suspect."""
    return {
        (r["accession"], r["row"]): {
            "price": str(i),
            "shares": "1",
            "role": "Director",
            "security": "Common Stock",
            "trade_notes": [],
            "other_notes": [],
        }
        for i, r in enumerate(r for e in data["baseline"] for r in e["rows"])
    }


class LabelTests(TestCase):
    def test_sample_is_fixed_and_separate_from_suspects(self):
        data = report()
        queue = build_queue(data, invented(data))
        data["baseline"].reverse()
        self.assertEqual(
            [e["id"] for e in queue],
            [e["id"] for e in build_queue(data, invented(data))],
        )
        groups = [e["group"] for e in queue]
        self.assertEqual(groups[:SAMPLE], ["random"] * SAMPLE)
        self.assertEqual(set(groups[SAMPLE:]), {"suspect"})
        self.assertEqual(len({e["id"] for e in queue}), len(queue))

    def test_suspects(self):
        def event(prices, ticker="ABC", note=""):
            return {
                "ticker": ticker,
                "rows": [
                    {
                        "owner_cik": str(i),
                        "traded": "2025-01-02",
                        "price": p,
                        "trade_notes": [note],
                        "other_notes": [],
                    }
                    for i, p in enumerate(prices)
                ],
            }

        self.assertFalse(suspect(event(["1", "1", "2"])))
        self.assertTrue(suspect(event(["1", "1", "1"])))
        self.assertTrue(suspect(event(["1", "2", "3"], ticker="NONE")))
        self.assertTrue(
            suspect(event(["1", "2", "3"], note="A registered direct offering"))
        )

    def test_labels_are_validated_saved_and_reloaded(self):
        data = report()
        queue = build_queue(data, invented(data))
        path = Path(self.enterContext(TemporaryDirectory())) / "labels/v.json"
        first = queue[0]["id"]
        with TestClient(create_app(queue, path)) as client:
            self.assertIn("Label clusters", client.get("/").text)
            # The labeler must not see why a cluster was chosen.
            self.assertNotIn("group", client.get("/queue").json()[0])
            for body, status in [
                ({"id": "missing", "label": "real"}, 404),
                ({"id": first, "label": "maybe"}, 422),
                ({"id": first, "label": "not real"}, 422),
                ({"id": first, "label": "not real", "reason": "invented"}, 422),
            ]:
                self.assertEqual(
                    client.post("/label", json=body).status_code, status, body
                )
            self.assertFalse(path.exists())
            body = {"id": first, "label": "not real", "reason": "data error"}
            self.assertEqual(client.post("/label", json=body).status_code, 200)
            # A form or script on another site cannot send JSON without permission.
            plain = client.post(
                "/label",
                content=json.dumps(body),
                headers={"Content-Type": "text/plain"},
            )
            self.assertEqual(plain.status_code, 422)
            self.assertEqual(
                client.get("/queue", headers={"Host": "evil.example"}).status_code, 400
            )
        self.assertEqual(load(path)[first]["group"], "random")
        with TestClient(create_app(queue, path)) as client:
            answer = client.get("/queue").json()[0]["answer"]
            self.assertEqual(answer["reason"], "data error")
        path.write_text(path.read_text().replace("direct-purchase-v2", "other"))
        with self.assertRaisesRegex(ValueError, "different rule version"):
            load(path)

    def test_score_uses_only_a_complete_random_sample(self):
        def item(label, group="random"):
            return {"label": label, "group": group, "reason": ""}

        labels = {str(i): item("real") for i in range(SAMPLE - 1)}
        labels["s"] = item("not real", "suspect")
        self.assertIsNone(score(labels)["precision"])
        labels["last"] = item("unsure")
        result = score(labels)
        self.assertEqual(result["precision"]["confirmed_real"], 0.99)
        self.assertEqual(result["precision"]["if_every_unsure_were_real"], 1.0)
        self.assertEqual(result["suspect"]["not real"], 1)
        low, high = interval(80, 100)
        self.assertAlmostEqual(low, 0.711, places=3)
        self.assertAlmostEqual(high, 0.867, places=3)

    def test_compare_stays_blind_until_the_person_finishes(self):
        def item(label):
            keys = ("reason", "note", "source", "ticker", "filing_date")
            return {"label": label, **dict.fromkeys(keys, "")}

        suggested = {"a": item("real"), "b": item("not real")}
        with self.assertRaisesRegex(ValueError, "1 left"):
            compare({"a": item("real")}, suggested, ["a", "b"])
        mine = {"a": item("real"), "b": item("unsure")}
        result = compare(mine, suggested, ["a", "b"])
        self.assertEqual((result["compared"], result["same_label"]), (2, 1))
        self.assertEqual(result["different"][0]["ai"]["label"], "not real")

    def test_ai_suggestions_cover_the_queue_and_are_marked(self):
        path = ROOT / f"labels/ai-{RULE_VERSION}.json"
        self.assertIn(
            "not labels checked", json.loads(path.read_text("utf-8"))["labeler"]
        )
        labels = load(path)
        data = report()
        sample = {e["id"] for e in build_queue(data, invented(data))[:SAMPLE]}
        random = {i for i, v in labels.items() if v["group"] == "random"}
        self.assertEqual(random, sample)
        for v in labels.values():
            self.assertEqual(v["label"] == "not real", bool(v["reason"]))
            self.assertTrue(v["note"])
