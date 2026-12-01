"""Executable resource rules and contextual plans; no database/model/provider IO."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from knowledge_store import KnowledgeStore, KnowledgeError, STORE, PRODUCTS
import planning
from search_query import ApiError


class PlanningTests(unittest.TestCase):
    def context(self, goal="Осмотреть поверхность"):
        return {"goal":goal, "areas":[{"id":"a", "name":"Приморье", "bbox":[132,43,133,44]}],
                "intervals":[{"id":"t1", "name":"Сезон А", "start":"2021-06-01", "end":"2021-08-31"},
                             {"id":"t2", "name":"Повтор", "start":"2025-06-01", "end":"2025-08-31"}], "plans":[]}

    def detail(self, keys, product="sentinel-2", **metadata):
        return {"files":[{"key":key,"title":key,"size":10,"media":"image/tiff"} for key in keys],
                "metadata":{"collection":PRODUCTS[product]["collection"], **metadata}}

    def test_surface_and_vegetation_have_distinct_explainable_resources(self):
        surface = planning.get_profile("sentinel-2", "surface")
        vegetation = planning.get_profile("sentinel-2", "vegetation")
        self.assertEqual([r["asset_keys"][0] for r in surface["required"]], ["B02","B03","B04","SCL"])
        self.assertIn("B08", [r["asset_keys"][0] for r in vegetation["required"]])
        self.assertTrue(surface["sources"])
        self.assertTrue(surface["limitations"])
        surface["required"].clear()
        self.assertTrue(planning.get_profile("sentinel-2", "surface")["required"])
        planned = planning.recommend(self.context("Сравнить растительный покров двух сезонов"))
        self.assertEqual([p["profile_id"] for p in planned["plans"]], ["vegetation", "vegetation"])
        self.assertEqual([p["interval_id"] for p in planned["plans"]], ["t1","t2"])
        self.assertFalse(planned["unknowns"])

    def test_terrain_does_not_inherit_optical_dates(self):
        result = planning.recommend(self.context("Рельеф как отдельный материал"))
        self.assertEqual(len(result["plans"]),1)
        p = result["plans"][0]
        self.assertEqual((p["product"],p["date_query"],p["interval_id"]), ("copernicus-dem","none",None))
        alos = planning.recommend(self.context("Рельеф"),products=["alos-dem"])["plans"][0]
        self.assertEqual(alos["observation_interval"],{"start":"2006-01-01","end":"2011-12-31"})

    def test_unclear_and_unsupported_methods_do_not_guess_rgb(self):
        for goal in ["Помогите с геологией", "Сделать InSAR", "Вычислить индекс"]:
            result = planning.recommend(self.context(goal))
            self.assertEqual(result["plans"],[])
            self.assertTrue(any(u["blocking"] for u in result["unknowns"]))
        self.assertEqual(planning.recommend(self.context(),intent="invented")["unknowns"][0]["code"], "unsupported_method")

    def test_two_areas_two_intervals_require_explicit_links(self):
        context = self.context()
        context["areas"].append({"id":"b","name":"Другой участок","bbox":[10,20,11,21]})
        result = planning.recommend(context)
        self.assertEqual(result["plans"],[])
        self.assertIn("pairing_required",[u["code"] for u in result["unknowns"]])
        context["plans"]=[{"area_id":"a","interval_id":"t1"},{"area_id":"b","interval_id":"t2"}]
        result = planning.recommend(context)
        self.assertEqual([(p["area_id"],p["interval_id"]) for p in result["plans"]],[("a","t1"),("b","t2")])

    def test_landsat_sensor_semantics_and_product_replacement(self):
        context = self.context("Сравнить растительный покров")
        context["intervals"][0].update(start="1990-06-01",end="1990-08-31")
        result = planning.recommend(context)
        self.assertTrue(all(p["product"]=="landsat" for p in result["plans"]))
        for platform in ["landsat-5","landsat-9"]:
            detail = self.detail(["blue","green","red","nir08","qa_pixel","qa_radsat"], "landsat", properties={"platform":platform})
            expanded = planning.expand_scene("landsat","vegetation",detail)
            self.assertTrue(expanded["complete"])
            self.assertEqual({f["asset"] for f in expanded["files"]},{"blue","green","red","nir08","qa_pixel","qa_radsat"})
            self.assertFalse(any(f["asset"].startswith("SR_") for f in expanded["files"]))
        with self.assertRaises(ApiError):
            planning.get_profile("copernicus-dem","vegetation")
        self.assertEqual(planning.get_profile("copernicus-dem",None)["id"],"terrain")
        self.assertIn("incompatible_profile",[u["code"] for u in planning.recommend(self.context("Температура"),products=["sentinel-2"])["unknowns"]])

    def test_required_missing_is_not_a_complete_scene_and_urls_are_ignored(self):
        detail = self.detail(["B02","B03","B04"])
        detail["files"][0]["href"]="https://arbitrary.invalid/forged"
        expanded = planning.expand_scene("sentinel-2","surface",detail)
        self.assertFalse(expanded["complete"])
        self.assertEqual(expanded["missing"][0]["asset_keys"],["SCL"])
        self.assertFalse(any("href" in f for f in expanded["files"]))
        detail["metadata"]["collection"]="landsat-c2-l2"
        with self.assertRaises(ApiError):
            planning.expand_scene("sentinel-2","surface",detail)

    def test_aster_assets_retain_internal_band_indices(self):
        detail = self.detail(["VNIR","SWIR"], "aster")
        detail["files"][0]["raster_bands"]=[{}, {}, {}]
        detail["files"][1]["raster_bands"]=[{} for _ in range(6)]
        result = planning.expand_scene("aster","spectral",detail)
        self.assertTrue(result["complete"])
        self.assertEqual(result["files"][1]["band_indices"],[1,2,3,4,5,6])
        detail["files"][1]["raster_bands"].pop()
        result = planning.expand_scene("aster","spectral",detail)
        self.assertFalse(result["complete"])
        self.assertEqual(result["missing"][0]["reason"],"missing_internal_band")

    def test_worldcover_requires_supported_year_and_deduplicates_same_release(self):
        context = self.context("Карта покрова WorldCover")
        result = planning.recommend(context)
        self.assertEqual(result["plans"][0]["release_year"],2021)
        self.assertTrue(result["plans"][1]["unknowns"][0]["blocking"])
        context["intervals"][1].update(start="2021-09-01",end="2021-09-30")
        result=planning.recommend(context)
        self.assertEqual(len(result["plans"]),1)
        self.assertEqual(planning.validate_plan("esa-worldcover",context["areas"][0],context["intervals"][0],release_year=2025)[0]["code"],"release_year_required")

    def test_jrc_modis_and_3dep_keep_distinct_semantics(self):
        jrc = planning.recommend(self.context("Историческая встречаемость воды"))["plans"][0]
        self.assertEqual(jrc["date_query"],"none")
        self.assertEqual(jrc["observation_interval"]["end"],"2020-12-31")
        modis = planning.get_profile("modis-lst","thermal")
        self.assertEqual([r["asset_keys"][0] for r in modis["required"]],["LST_Day_1km","QC_Day"])
        self.assertEqual(modis["required"][0]["scale"],0.02)
        self.assertNotIn("rescale",json.dumps(modis))
        context = self.context("Рельеф")
        result = planning.recommend(context,products=["usgs-3dep"])
        self.assertFalse(result["plans"])
        self.assertEqual(result["unknowns"][0]["code"],"outside_3dep_region")
        context["areas"][0]["bbox"]=[-122,46,-121,47]
        result=planning.recommend(context,products=["usgs-3dep"])
        self.assertEqual(len(result["plans"]),1)
        self.assertFalse(result["plans"][0]["unknowns"][0]["blocking"])

    def test_worldcover_explicit_release_does_not_require_observation_interval(self):
        area = self.context()["areas"][0]
        for year in (2020, 2021):
            self.assertEqual(planning.validate_plan("esa-worldcover", area, release_year=year), [])
        for year in (2019, None, "2021", True):
            unknowns = planning.validate_plan("esa-worldcover", area, release_year=year)
            self.assertEqual([u["code"] for u in unknowns], ["release_year_required"])
        for product in ("sentinel-2", "landsat", "modis-lst"):
            self.assertEqual(planning.validate_plan(product, area)[0]["code"], "interval_required")

    def test_worldcover_recommendation_asks_for_year_instead_of_observation_interval(self):
        context = self.context("Карта покрова WorldCover")
        context["intervals"] = []
        result = planning.recommend(context)
        self.assertEqual(result["plans"], [])
        self.assertEqual([u["code"] for u in result["unknowns"]], ["release_year_required"])
        for year in (2020, 2021):
            context["goal"] = f"Карта покрова WorldCover за{year}год"
            result = planning.recommend(context)
            self.assertEqual(result["unknowns"], [])
            self.assertEqual(len(result["plans"]), 1)
            self.assertEqual(result["plans"][0]["release_year"], year)
            self.assertIsNone(result["plans"][0]["interval_id"])
            self.assertEqual(result["plans"][0]["unknowns"], [])
        for goal in ("Карта покрова WorldCover за 2020–2021 годы", "Карта покрова WorldCover за 2019 год"):
            context["goal"] = goal
            self.assertEqual(planning.recommend(context)["unknowns"][0]["code"], "release_year_required")
        for goal in ("Сравнить растительный покров", "Тепловой контекст MODIS"):
            context["goal"] = goal
            self.assertEqual(planning.recommend(context)["unknowns"][0]["code"], "interval_required")

    def test_explicit_worldcover_year_does_not_multiply_optical_intervals(self):
        context = self.context("Карта покрова WorldCover за 2021 год")
        result = planning.recommend(context)
        self.assertEqual(len(result["plans"]), 1)
        self.assertEqual(result["plans"][0]["release_year"], 2021)
        self.assertIsNone(result["plans"][0]["interval_id"])
        context["goal"] = "Карта покрова WorldCover за 2019 год"
        result = planning.recommend(context)
        self.assertEqual(result["plans"], [])
        self.assertEqual(result["unknowns"][0]["code"], "release_year_required")

    def test_worldcover_year_only_domain_plan_has_annual_query(self):
        import guided
        area = guided.clean_area(self.context()["areas"][0], {"id":"test-session"})
        context = {"areas":[area], "intervals":[]}
        plan = guided.clean_plan({"name":"Карта 2021", "area_id":area["id"],
                                  "product":"esa-worldcover", "profile_id":"cover", "release_year":2021}, context)
        self.assertEqual(plan["unknowns"], [])
        self.assertIsNone(plan["interval_id"])
        self.assertEqual(plan["release_year"], 2021)
        query = guided._run(plan, context)["query"]
        self.assertEqual((query["start"], query["end"]), ("2021-01-01", "2021-12-31"))
        with self.assertRaises(ApiError):
            guided.clean_plan({"name":"Карта 2019", "area_id":area["id"], "product":"esa-worldcover",
                               "profile_id":"cover", "release_year":2019}, context)

    def test_all_11_products_have_profiles_and_honest_capabilities_nasa_rejected(self):
        self.assertEqual(len(PRODUCTS),11)
        with patch.dict(sys.modules,{"preparation_handlers":None}):
            for product in PRODUCTS:
                self.assertTrue(planning.profiles_for(product))
                self.assertEqual(planning.capabilities(product)["crop"],"not_implemented")
                self.assertTrue(planning.capabilities(product)["original"])
        fake=types.ModuleType("preparation_handlers")
        fake.accepted_profiles=lambda:{"sentinel-2":"cog"}
        with patch.dict(sys.modules,{"preparation_handlers":fake}):
            self.assertEqual(planning.capabilities("sentinel-2")["crop"],"supported")
            self.assertEqual(planning.capabilities("landsat")["crop"],"not_implemented")
        for fn in [lambda:planning.get_profile("srtm",None),lambda:planning.capabilities("srtm"),lambda:planning.recommend(self.context(),products=["srtm"])]:
            with self.assertRaises(ApiError):fn()

    def test_material_knowledge_is_validated_and_old_snapshots_remain_readable(self):
        data=deepcopy(STORE.data)
        data["material_profiles"][0]["product"]="missing-product"
        with self.assertRaises(KnowledgeError):KnowledgeStore(data)
        data=deepcopy(STORE.data);data["material_profiles"][0]["required"][0]["band_indices"]=[0]
        with self.assertRaises(KnowledgeError):KnowledgeStore(data)
        data=deepcopy(STORE.data);data.pop("material_profiles")
        self.assertEqual(KnowledgeStore(data).material_profiles("landsat"),[])


if __name__ == "__main__":
    unittest.main()
