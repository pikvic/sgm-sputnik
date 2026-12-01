"""Pure editorial knowledge checks: no database, model, or provider request."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from catalog import PRODUCTS, public_catalog
from knowledge_store import KnowledgeError, KnowledgeStore, STORE, assistant_projection, list_tasks, load_knowledge


class KnowledgeTests(unittest.TestCase):
    def changed(self, mutate):
        data = deepcopy(STORE.data)
        mutate(data)
        return data

    def test_six_product_search_contract_is_preserved(self):
        expected = {
            "sentinel-2": ("sentinel-2-l2a", "2015-06-27", None),
            "landsat": ("landsat-c2-l2", "1982-08-22", None),
            "aster": ("aster-l1t", "2000-03-04", "2006-12-31"),
            "copernicus-dem": ("cop-dem-glo-30", None, None),
            "sentinel-1": ("sentinel-1-rtc", "2014-10-01", None),
            "sentinel-5p-so2": ("sentinel-5p-l2-netcdf", "2018-04-30", None),
        }
        self.assertTrue(set(expected) <= set(PRODUCTS))
        for product_id, values in expected.items():
            product = PRODUCTS[product_id]
            self.assertEqual((product["collection"], product["start"], product.get("end")), values)
        self.assertEqual(PRODUCTS["sentinel-5p-so2"]["filter"], {"s5p:product_name": {"eq": "so2"}})
        self.assertNotIn("filter", next(p for p in public_catalog() if p["id"] == "sentinel-5p-so2"))

    def test_every_selected_rule_and_source_is_shared_by_ui_and_model(self):
        catalogue = public_catalog()
        projection = assistant_projection("discuss", product_ids=list(PRODUCTS))
        model = {row["id"]: row for row in projection["products"]}
        for card in catalogue:
            profile = model[card["id"]]
            self.assertEqual(card["knowledge_version"], projection["knowledge_version"])
            self.assertEqual(card["limits"], card["mandatory_limits"])
            self.assertEqual(card["mandatory_limits"], profile["limits"])
            self.assertEqual(card["selection_checks"], profile["selection_checks"])
            self.assertEqual(card["required_checks"], profile["required_checks"])
            self.assertEqual([s["id"] for s in card["sources"]], profile["source_ids"])
            self.assertTrue(all(c["status"] == "not_checked" for c in card["required_checks"]))
        self.assertEqual(len(projection["principles"]), 10)
        self.assertEqual([len(card["selection_checks"]) for card in catalogue[:6]], [2] * 6)
        self.assertEqual([len(card["limits"]) for card in catalogue[:6]], [3, 4, 3, 4, 3, 4])

    def test_all_candidates_remain_visible_when_one_product_is_selected(self):
        for mode in ("discuss", "scenes"):
            projection = assistant_projection(mode, product_id="sentinel-1")
            self.assertEqual(projection["candidate_ids"], list(PRODUCTS))
            self.assertEqual([row["id"] for row in projection["candidates"]], list(PRODUCTS))
            self.assertEqual([row["id"] for row in projection["products"]], ["sentinel-1"])
            self.assertTrue(all(row["caveat"] for row in projection["candidates"]))
            self.assertIn("InSAR", projection["products"][0]["limits"][0])

    def test_explicit_materials_are_not_lost_or_repeated(self):
        projection = assistant_projection("discuss", product_id="landsat",
                                          product_ids=["landsat", "copernicus-dem"])
        self.assertEqual([p["id"] for p in projection["products"]], ["landsat", "copernicus-dem"])
        self.assertEqual(assistant_projection("discuss")["products"], [])
        with self.assertRaises(KnowledgeError):
            assistant_projection("discuss", product_ids=["unknown"])
        with self.assertRaises(KnowledgeError):
            assistant_projection("scenes")

    def test_archive_limit_belongs_to_the_offering(self):
        product = STORE.tables["products"]["aster"]
        offering = STORE.tables["offerings"][product["offering_ids"][0]]
        self.assertEqual(offering["end"], "2006-12-31")
        self.assertTrue(offering["limit_ids"])
        self.assertNotIn(offering["limit_ids"][0], product["limit_ids"])
        self.assertIn("2006", assistant_projection("scenes", "aster")["products"][0]["limits"][0])

    def test_projections_are_independent_copies(self):
        ui = public_catalog()
        ui[0]["limits"].clear()
        ui[0]["offering"]["fixed_query"]["bad"] = True
        model = assistant_projection("discuss", "sentinel-2")
        model["products"][0]["selection_checks"].clear()
        self.assertEqual(len(public_catalog()[0]["limits"]), 3)
        self.assertEqual(len(assistant_projection("scenes", "sentinel-2")["products"][0]["selection_checks"]), 2)
        self.assertEqual(public_catalog()[0]["offering"]["fixed_query"], {})

    def test_rejects_duplicate_ids_in_every_table(self):
        for table in KnowledgeStore.TABLES:
            with self.subTest(table=table), self.assertRaisesRegex(KnowledgeError, "Duplicate"):
                KnowledgeStore(self.changed(lambda data: data[table].append(deepcopy(data[table][0]))))

    def test_rejects_missing_rules_sources_and_foreign_keys(self):
        mutations = [
            lambda d: d["products"][0].update(selection_check_ids=[]),
            lambda d: d["products"][0].update(limit_ids=[]),
            lambda d: d["products"][0].update(source_ids=[]),
            lambda d: d["products"][0].update(observable_ids=["missing"]),
            lambda d: d["products"][0].update(offering_ids=["missing"]),
            lambda d: d["products"][0].update(selection_check_ids=["missing"]),
            lambda d: d["conditions"][0].update(source_ids=["missing"]),
            lambda d: d["offerings"][0].update(product_id="missing"),
            lambda d: d["offerings"][0].update(source_ids=["missing"]),
            lambda d: d["sources"][0].pop("url"),
            lambda d: d["sources"][0].pop("checked_on"),
            lambda d: d["sources"][0].update(url="javascript:bad"),
            lambda d: d["products"][0].update(observables="invalid"),
            lambda d: d["products"][0].pop("description"),
            lambda d: d["conditions"][0].update(kind="invalid"),
            lambda d: d["offerings"][0].update(collection="wrong-collection"),
            lambda d: d["offerings"][0].update(dataset_url="https://example.org/incorrect"),
            lambda d: d["offerings"][0].update(fixed_query={"unexpected": {"eq": "value"}}),
            lambda d: d["products"][0].update(limit_ids=["sentinel-2-selection_check-1"]),
        ]
        for index, mutation in enumerate(mutations):
            with self.subTest(index=index), self.assertRaises(KnowledgeError):
                KnowledgeStore(self.changed(mutation))

    def test_rejects_missing_so2_filter_or_wrong_collection(self):
        for mutation in (
            lambda row: row.update(fixed_query={}),
            lambda row: row.update(fixed_query={"s5p:product_name": {"eq": "no2"}}),
            lambda row: row.update(collection="some-other-collection"),
        ):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(KnowledgeError, "SO2"):
                data = deepcopy(STORE.data)
                mutation(next(row for row in data["offerings"] if row["product_id"] == "sentinel-5p-so2"))
                KnowledgeStore(data)

    def test_rejects_invalid_period_and_missing_check_consumer(self):
        mutations = [
            lambda d: d["offerings"][0].update(start="2026-99-99"),
            lambda d: d["offerings"][0].update(end="2000-01-01"),
            lambda d: d["offerings"][3].update(start="2026-01-01"),
            lambda d: d["sources"][0].update(checked_on="not-a-date"),
            lambda d: next(c for c in d["conditions"] if c["kind"] == "selection_check").pop("consumer"),
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation), self.assertRaises(KnowledgeError):
                KnowledgeStore(self.changed(mutation))

    def test_rejects_duplicate_json_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for table, data in STORE.data.items():
                (root / f"{table}.json").write_text(json.dumps(data), encoding="utf-8")
            path = root / "metadata.json"
            path.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
            with self.assertRaisesRegex(KnowledgeError, "Duplicate JSON key"):
                load_knowledge(root)

    def test_nasa_is_disabled_in_every_active_projection_but_knowledge_is_preserved(self):
        self.assertFalse(STORE.tables["products"]["srtm"]["enabled"])
        self.assertNotIn("srtm", PRODUCTS)
        self.assertNotIn("srtm", {row["id"] for row in public_catalog()})
        self.assertNotIn("srtm", assistant_projection("discuss")["candidate_ids"])
        with self.assertRaisesRegex(KnowledgeError, "disabled"):
            assistant_projection("scenes", "srtm")
        offering = STORE.get_offering("srtm")
        self.assertEqual(offering["provider"], "nasa-cmr")
        self.assertEqual(offering["collection"], "SRTMGL3_003")
        self.assertEqual(offering["date_query"], "none")
        self.assertEqual(offering["observation_interval"], {"start": "2000-02-11", "end": "2000-02-21"})
        self.assertEqual(offering["access"]["files"], "earthdata_login_external")
        self.assertFalse(offering["access"]["download_verified"])
        offering["access"]["download_verified"] = True
        self.assertFalse(STORE.get_offering("srtm")["access"]["download_verified"])

    def test_srtm_cannot_silently_acquire_optical_dates_or_claim_download(self):
        mutations = [
            lambda row: row.update(date_query="required", start="2000-02-11", end="2000-02-21"),
            lambda row: row.update(collection="SRTMGL1_003"),
            lambda row: row.update(observation_interval={"start": "2019-01-01", "end": "2019-12-31"}),
            lambda row: row["access"].update(download_verified=True),
            lambda row: row.update(access=[]),
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation), self.assertRaises(KnowledgeError):
                data = deepcopy(STORE.data)
                mutation(next(row for row in data["offerings"] if row["product_id"] == "srtm"))
                KnowledgeStore(data)

    def test_demo_tasks_keep_both_epochs_and_explicitly_adapt_terrain_to_mpc(self):
        tasks = {task["id"]: task for task in list_tasks()}
        self.assertEqual(set(tasks), {"visible_mine_surface", "two_epochs", "lineaments"})
        mine = tasks["visible_mine_surface"]["materials"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["product_id"], "sentinel-2")
        self.assertEqual(mine[0]["bbox"], [-70.62, -17.25, -70.61, -17.24])
        self.assertEqual((mine[0]["start"], mine[0]["end"]), ("2019-01-01", "2019-12-31"))
        epochs = tasks["two_epochs"]["materials"]
        self.assertEqual([(row["role"], row["product_id"], row["start"], row["end"]) for row in epochs],
                         [("before", "landsat", "2001-09-22", "2001-09-22"),
                          ("after", "landsat", "2021-09-12", "2021-09-12")])
        self.assertEqual(epochs[0]["bbox"], epochs[1]["bbox"])
        self.assertEqual(epochs[0]["bbox"], [147.78, 62.63, 147.96, 62.73])
        optical, terrain = tasks["lineaments"]["materials"]
        self.assertEqual((optical["product_id"], optical["start"], optical["end"]),
                         ("landsat", "2019-06-01", "2019-08-31"))
        self.assertEqual((terrain["product_id"], terrain["start"], terrain["end"]), ("copernicus-dem", None, None))
        self.assertIn("заменяет", tasks["lineaments"]["candidate_caveat"])
        self.assertEqual(optical["bbox"], terrain["bbox"])
        self.assertEqual(terrain["bbox"], [104.3, 51.6, 104.5, 51.8])
        for task in tasks.values():
            self.assertEqual(task["knowledge_version"], STORE.version)
            self.assertEqual(task["aoi_status"], "approximate_demo")
            self.assertTrue(task["sources"])
            self.assertTrue(all(row["required"] for row in task["materials"]))
            self.assertTrue(all(row["aoi_status"] == "approximate_demo" for row in task["materials"]))
            self.assertTrue(any(item["document"].endswith("25-live-source-check.md") for item in task["provenance"]))
            self.assertTrue(any("авторск" in text for text in task["limitations"]))
            self.assertTrue(any("внешних инструментах" in text for text in task["limitations"]))
        # Demo dates and AOIs stay in tasks, while known-product search remains independent.
        self.assertEqual(PRODUCTS["landsat"]["start"], "1982-08-22")
        self.assertTrue(all("bbox" not in row for row in STORE.tables["products"].values()))
        tasks["lineaments"]["materials"][1]["bbox"][0] = 0
        self.assertEqual(list_tasks()[2]["materials"][1]["bbox"][0], 104.3)

    def test_rejects_broken_task_links_dates_roles_and_bbox(self):
        mutations = [
            lambda d: d["tasks"][0].update(source_ids=["missing"]),
            lambda d: d["tasks"][0].update(observable_ids=["missing"]),
            lambda d: d["tasks"][0].update(observable_ids=["surface-elevation"]),
            lambda d: d["tasks"][0]["materials"][0].update(product_id="missing"),
            lambda d: d["tasks"][0]["materials"][0].update(role="missing"),
            lambda d: d["tasks"][0]["materials"][0].update(product_id="sentinel-1"),
            lambda d: d["roles"][0].update(product_ids=["missing"]),
            lambda d: d["roles"][0].update(observable_ids=["surface-elevation"]),
            lambda d: d["tasks"][2]["materials"][1].update(start="2019-06-01", end="2019-08-31"),
            lambda d: d["tasks"][0]["materials"][0].update(start="2001-01-01"),
            lambda d: d["tasks"][0]["materials"][0].update(bbox=[0, 0, 999, 1]),
            lambda d: d["tasks"][0]["materials"][0].update(bbox=[True, 0, 1, 1]),
            lambda d: d["tasks"][0]["materials"].append(deepcopy(d["tasks"][0]["materials"][0])),
            lambda d: d["tasks"][0].pop("provenance"),
            lambda d: d["tasks"][0].update(aoi_status="author_exact"),
        ]
        for index, mutation in enumerate(mutations):
            with self.subTest(index=index), self.assertRaises(KnowledgeError):
                KnowledgeStore(self.changed(mutation))

    def test_model_task_candidates_share_ui_links_without_demo_coordinates(self):
        ui = {task["id"]: task for task in list_tasks()}
        candidates = assistant_projection("discuss")["task_candidates"]
        self.assertEqual({task["id"] for task in candidates}, set(ui))
        for candidate in candidates:
            task = ui[candidate["id"]]
            for field in ("title", "question", "observable_sign", "observable_ids", "source_ids"):
                self.assertEqual(candidate[field], task[field])
            self.assertEqual(candidate["caveat"], task["candidate_caveat"])
            self.assertEqual(candidate["materials"],
                             [{key: row[key] for key in ("role", "product_id", "required")}
                              for row in task["materials"]])
            for material in candidate["materials"]:
                self.assertFalse({"bbox", "start", "end"} & set(material))


if __name__ == "__main__":
    unittest.main()
