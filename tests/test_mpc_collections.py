"""Catalogue expansion contracts: time semantics, access, rendering and AI visibility."""
from copy import deepcopy
import json
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import app
import assistant
import settings as cfg
from knowledge_store import KnowledgeError, KnowledgeStore, STORE, PRODUCTS
from search_query import ApiError, normalize_search


NEW = {'alos-dem': 'alos-dem', 'usgs-3dep': '3dep-seamless', 'esa-worldcover': 'esa-worldcover',
       'jrc-gsw': 'jrc-gsw', 'modis-lst': 'modis-11A2-061'}


class MpcCollectionsTests(unittest.TestCase):
    def test_all_new_products_are_visible_to_catalog_and_assistant(self):
        self.assertEqual(len(PRODUCTS), 11)
        self.assertTrue(all(p['provider'] == 'mpc' for p in PRODUCTS.values()))
        self.assertEqual({p['id'] for p in STORE.public_catalog()}, set(PRODUCTS))
        self.assertEqual({p['id'] for p in STORE.legacy_knowledge()['products']}, set(PRODUCTS))
        self.assertEqual(set(STORE.assistant_projection('discuss')['candidate_ids']), set(PRODUCTS))
        for key, collection in NEW.items():
            self.assertEqual(PRODUCTS[key]['collection'], collection)
            profile = STORE.assistant_projection('scenes', key)['products'][0]
            self.assertTrue(profile['limits'])
            self.assertTrue(profile['selection_checks'])
            self.assertTrue(all(c['status'] == 'not_checked' for c in profile['required_checks']))

    def test_static_products_ignore_optical_dates_and_temporal_products_use_them(self):
        for key in ('alos-dem', 'usgs-3dep', 'jrc-gsw'):
            params = {'product': key, 'bbox': '132,43,133,44'}
            self.assertEqual(normalize_search(params), normalize_search({**params, 'start': '2025-01-01', 'end': '2025-02-01'}))
        query = normalize_search({'product': 'esa-worldcover', 'bbox': '132,43,133,44',
                                  'start': '2025-01-01', 'end': '2025-12-31'})
        self.assertTrue(query['outside_archive'])
        with self.assertRaises(ApiError):
            normalize_search({'product': 'modis-lst', 'bbox': '132,43,133,44'})

    def test_new_collection_searches_use_shared_provider_and_keep_intervals(self):
        for key, collection in NEW.items():
            params = {'product': key, 'bbox': '132,43,133,44', 'start': '2021-01-01', 'end': '2021-01-08'}
            item = {'id': 'sample', 'collection': collection, 'properties': {
                'datetime': None, 'start_datetime': '2021-01-01T00:00:00Z', 'end_datetime': '2021-01-08T23:59:59Z'},
                'geometry': None, 'assets': {'data': {'href': 'https://example.blob.core.windows.net/c/data.tif', 'roles': ['data']}}}
            with self.subTest(product=key), patch.object(app, 'read_json', return_value={'features': [item], 'links': []}) as read:
                result = app.search(params)
                url = urlsplit(read.call_args.args[0]); query = parse_qs(url.query)
                self.assertEqual(url.hostname, app.HOST)
                self.assertEqual(query['collections'], [collection])
                self.assertEqual('datetime' in query, key in ('esa-worldcover', 'modis-lst'))
                self.assertEqual(result['items'][0]['end_date'], '2021-01-08T23:59:59Z')

    def test_disabled_product_cannot_trigger_search_or_item_lookup(self):
        with patch.object(app, 'read_json') as read, patch.object(app.nasa_source, 'search') as nasa:
            for operation in (app.search, app.item_for):
                with self.assertRaises(ApiError):
                    operation({'product': 'srtm', 'bbox': '132,43,133,44', 'id': 'N43E132.SRTMGL3.hgt'})
            read.assert_not_called(); nasa.assert_not_called()

    def test_disabled_flag_and_templates_are_validated(self):
        data = deepcopy(STORE.data)
        data['products'][0]['enabled'] = 'false'
        with self.assertRaisesRegex(KnowledgeError, 'enabled'):
            KnowledgeStore(data)
        data = deepcopy(STORE.data)
        data['tasks'][2]['materials'][1]['product_id'] = 'srtm'
        with self.assertRaisesRegex(KnowledgeError, 'Disabled task product'):
            KnowledgeStore(data)
        data = deepcopy(STORE.data)
        next(p for p in data['products'] if p['id'] == 'modis-lst')['enabled'] = False
        store = KnowledgeStore(data)
        self.assertNotIn('modis-lst', store.legacy_products())
        self.assertNotIn('modis-lst', store.assistant_projection('discuss')['candidate_ids'])

    def test_modis_preview_and_map_use_numeric_asset_with_explicit_scale(self):
        item = {'id': 'MOD11A2.sample', 'collection': 'modis-11A2-061', 'properties': {},
                'assets': {'LST_Day_1km': {'href': 'https://example.blob.core.windows.net/c/lst.tif', 'roles': ['data']}}}
        details = app.scene_detail(item, 'https://planetarycomputer.microsoft.com/api/stac/v1/items/example')
        for field in ('preview', 'tilejson'):
            url = urlsplit(details[field]); query = parse_qs(url.query)
            self.assertEqual(url.hostname, app.HOST)
            self.assertEqual(query['assets'], ['LST_Day_1km'])
            self.assertEqual(query['rescale'], ['13000,16000'])
            self.assertEqual(query['nodata'], ['0'])
        self.assertIn('260–320 K', details['preview_note'])
        self.assertFalse(details['requires_login'])
        item['assets'] = {}
        details = app.scene_detail(item, 'source')
        self.assertIsNone(details['preview']); self.assertIsNone(details['tilejson'])

    def test_render_configuration_rejects_unexpected_or_invalid_parameters(self):
        for change in ({'url': 'https://example.org'}, {'rescale': 'nan,1'}, {'colormap_name': 'unknown'}, {'nodata': float('nan')}):
            data = deepcopy(STORE.data)
            next(o for o in data['offerings'] if o['product_id'] == 'modis-lst')['render'].update(change)
            with self.subTest(change=change), self.assertRaises(KnowledgeError):
                KnowledgeStore(data)

    def test_expanded_candidates_fit_initial_assistant_budget(self):
        projection = STORE.assistant_projection('discuss')
        messages = [{'role': 'system', 'content': assistant.SYSTEM},
                    {'role': 'user', 'content': json.dumps({'knowledge': projection, 'request': 'Подобрать данные для геологического участка.'}, ensure_ascii=False)}]
        self.assertLess(len(json.dumps(messages, ensure_ascii=False).encode()), cfg.AI_MAX_PROMPT_BYTES)


if __name__ == '__main__':
    unittest.main()
