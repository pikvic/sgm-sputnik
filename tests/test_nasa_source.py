"""NASA fixtures follow the live protocol in 25-live-source-check.md."""

import copy
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

import nasa_source as nasa


IDENTIFIER = "N51E104.SRTMGL3.hgt"
BASE = "https://data.lpdaac.earthdatacloud.nasa.gov"
DATA = f"{BASE}/lp-prod-protected/SRTMGL3.003/{IDENTIFIER}/{IDENTIFIER}.zip"
PREVIEW = f"{BASE}/lp-prod-public/SRTMGL3.003/{IDENTIFIER}/N51E104.SRTMGL3.jpg.2.jpg"
ITEM = {
    "type": "Feature", "id": IDENTIFIER, "collection": "SRTMGL3_003",
    "bbox": [103.9991667, 50.9991667, 105.0008333, 52.0008333],
    "geometry": {"type": "Polygon", "coordinates": [[[103.9991667, 50.9991667],
        [105.0008333, 50.9991667], [105.0008333, 52.0008333],
        [103.9991667, 52.0008333], [103.9991667, 50.9991667]]]},
    "properties": {"datetime": "2000-02-11T00:00:00.000Z",
        "start_datetime": "2000-02-11T00:00:00.000Z",
        "end_datetime": "2000-02-21T23:59:59.000Z"},
    "assets": {"hgt": {"href": DATA, "roles": ["data"]},
        "browse": {"href": PREVIEW, "roles": ["browse"]},
        "s3_hgt": {"href": "s3://lp-prod-protected/fake.hgt.zip", "roles": ["data"]}},
}


class NasaSourceTests(unittest.TestCase):
    def test_search_uses_static_dem_not_optical_dates(self):
        calls = []

        def read(url):
            calls.append(url)
            return {"features": [copy.deepcopy(ITEM)], "links": []}

        result = nasa.search({"bbox": "104.1,51.1,104.9,51.9", "start": "2019-01-01",
            "end": "2019-12-31", "cloud": "0", "product": "srtm"}, read)
        self.assertEqual(parse_qs(urlsplit(calls[0]).query), {
            "collections": ["SRTMGL3_003"], "bbox": ["104.1,51.1,104.9,51.9"], "limit": ["20"]})
        scene = result["items"][0]
        self.assertEqual(scene["assets"], ["hgt"])
        self.assertTrue(scene["requires_login"])
        self.assertEqual(scene["provider"], "nasa-cmr")
        self.assertEqual(scene["end_date"], "2000-02-21T23:59:59.000Z")
        self.assertIsNone(scene["cloud"])

    def test_cursor_is_reconstructed_for_our_search_and_empty_page_stops(self):
        token = "eyJqc29uIjoiW1wibHBjbG91ZFwiXSJ9=="
        next_url = nasa.STAC + "/search?" + urlencode({"collections": nasa.COLLECTION,
            "bbox": "0,0,1,1", "limit": "2", "cursor": token})
        calls = []

        def read(url):
            calls.append(url)
            return {"features": [copy.deepcopy(ITEM)] if len(calls) == 1 else [],
                "links": [{"rel": "next", "href": next_url}]}

        params = {"bbox": "104.1,51.1,104.9,51.9"}
        first = nasa.search(params, read)
        self.assertEqual(first["next"], token)
        second = nasa.search({**params, "token": first["next"]}, read)
        self.assertEqual(second, {"items": [], "next": None})
        query = parse_qs(urlsplit(calls[1]).query)
        self.assertEqual(query["cursor"], [token])
        self.assertEqual(query["bbox"], [params["bbox"]])
        self.assertEqual(query["limit"], ["20"])

    def test_external_next_and_browser_url_token_are_rejected(self):
        for href in ("https://evil.test/search?cursor=abc", "https://cmr.earthdata.nasa.gov@evil.test/search",
                     nasa.STAC + "/search?collections=wrong&cursor=abc"):
            with self.subTest(href=href), self.assertRaises(nasa.SourceError) as error:
                nasa.search({"bbox": "104,51,105,52"}, lambda _: {"features": [ITEM],
                    "links": [{"rel": "next", "href": href}]})
            self.assertEqual(error.exception.status, 502)
        with self.assertRaises(nasa.SourceError) as error:
            nasa.search({"bbox": "104,51,105,52", "token": "https://evil.test"},
                lambda _: self.fail("Invalid cursor must not reach network"))
        self.assertEqual(error.exception.status, 400)

    def test_assets_accept_only_the_observed_product_host_and_type(self):
        self.assertTrue(nasa.supported_asset_url(DATA))
        self.assertTrue(nasa.supported_asset_url(PREVIEW))
        self.assertTrue(nasa.downloadable(ITEM["assets"]["hgt"]))
        for href in (PREVIEW, DATA.replace("https:", "http:"), DATA.replace(BASE, BASE + ":443"),
            DATA.replace("https://", "https://user@"), DATA.replace(BASE, BASE + ".evil.test"),
            DATA + "?redirect=https://evil.test", DATA.replace("N51E104.SRTMGL3.hgt.zip", "page.html"),
            DATA.replace("/lp-prod-protected/", "/lp-prod-public/"), DATA + "#fragment"):
            with self.subTest(href=href):
                self.assertFalse(nasa.downloadable({"href": href, "roles": ["data"]}))
        self.assertFalse(nasa.downloadable({"href": DATA, "roles": ["thumbnail"]}))
        self.assertFalse(nasa.supported_asset_url("https://[bad"))

    def test_item_lookup_pins_identifier_collection_and_url(self):
        calls = []

        def read(url, **kwargs):
            calls.append((url, kwargs))
            return ITEM

        item, url = nasa.item_for({"id": IDENTIFIER}, read)
        self.assertEqual(item, ITEM)
        self.assertEqual(url, nasa.STAC + "/collections/SRTMGL3_003/items/" + IDENTIFIER)
        self.assertEqual(calls, [(url, {"item_lookup": True})])
        for identifier in ("..", "N51E104.SRTMGL1.hgt", "../" + IDENTIFIER,
                           IDENTIFIER + "?url=https://evil.test", "N99E999.SRTMGL3.hgt"):
            with self.subTest(identifier=identifier), self.assertRaises(nasa.SourceError):
                nasa.item_for({"id": identifier}, lambda *args, **kwargs: self.fail("Invalid ID"))
        wrong = {**ITEM, "collection": "SRTMGL1_003"}
        with self.assertRaises(nasa.SourceError):
            nasa.item_for({"id": IDENTIFIER}, lambda *args, **kwargs: wrong)

    def test_invalid_bbox_and_dateline_are_explicit(self):
        for bbox in ("170,51,-170,52", "nan,51,105,52", "104,52,105,51", "104,51,105"):
            with self.subTest(bbox=bbox), self.assertRaises(nasa.SourceError) as error:
                nasa.search({"bbox": bbox}, lambda _: self.fail("Invalid bbox"))
            self.assertEqual(error.exception.status, 400)

    def test_invalid_provider_shape_and_item_are_not_empty_search(self):
        for payload in ({"features": {}}, {}, {"features": [{**ITEM, "id": "bad"}]}):
            with self.subTest(payload=payload), self.assertRaises(nasa.SourceError) as error:
                nasa.search({"bbox": "104,51,105,52"}, lambda _: payload)
            self.assertEqual(error.exception.status, 502)


if __name__ == "__main__":
    unittest.main()
