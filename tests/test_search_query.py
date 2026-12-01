import unittest
from unittest.mock import patch

import app
import search_query
import research_context


class SearchQueryTests(unittest.TestCase):
    def test_same_conditions_have_same_identity_and_static_dem_ignores_optical_dates(self):
        params = {"product": "alos-dem", "bbox": "104.3,51.6,104.5,51.8"}
        first = search_query.normalize_search(params)
        second = search_query.normalize_search({**params, "start": "2019-01-01", "end": "2019-12-31", "token": "other"})
        self.assertEqual(first, second)
        self.assertEqual(first["provider"], "mpc")
        self.assertEqual(first["start"], "")

    def test_period_and_polygon_are_part_of_query_identity(self):
        params = {"product": "landsat", "bbox": "147.78,62.63,147.96,62.73", "start": "2001-09-22", "end": "2001-09-22"}
        first = search_query.normalize_search(params)
        self.assertNotEqual(first["id"], search_query.normalize_search({**params, "end": "2001-09-23"})["id"])
        restored = search_query.normalize_search(search_query.search_params(first))
        self.assertEqual(first, restored)

    def test_search_keeps_so2_filter_and_does_not_initialize_assistant(self):
        params = {"product": "sentinel-5p-so2", "bbox": "155,50,156,51", "start": "2025-01-01", "end": "2025-01-02"}
        with patch.object(app, "read_json", return_value={"features": [], "links": []}) as read:
            result = app.search(params)
        self.assertIn("s5p%3Aproduct_name", read.call_args[0][0])
        self.assertEqual(result["query"]["product"], params["product"])

    def test_geodesic_polygon_is_identical_in_context_and_search(self):
        bbox, region = research_context.circle([132, 43], 20)
        self.assertEqual(search_query.overlap(region, bbox, region), 100)

    def test_outside_archive_does_not_call_provider(self):
        with patch.object(app, "read_json") as read:
            result = app.search({"product": "aster", "bbox": "0,0,1,1", "start": "2025-01-01", "end": "2025-01-02"})
        read.assert_not_called()
        self.assertEqual(result["reason"], "outside_archive")
