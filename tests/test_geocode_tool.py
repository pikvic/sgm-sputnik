"""Offline native-tool/geocoder contract; no real database, provider or model."""
from contextlib import nullcontext
import unittest
from unittest.mock import MagicMock, patch

import assistant_tools
import gazetteer
import guided
import integrations
import storage


class GeocodeToolContractTests(unittest.TestCase):
    def test_find_place_uses_the_same_validated_name_as_the_form(self):
        session = {"id": "geocode-tool-fixture", "workspace_revision": 0,
                   "workspace": {}, "context": {}}
        database = MagicMock()
        database.execute.return_value.fetchone.return_value = {"n": 0}
        with patch.object(guided, "load", return_value=session), \
             patch.object(storage, "database", return_value=nullcontext(database)), \
             patch.object(gazetteer, "remember") as remember, \
             patch.object(storage, "record"), \
             patch.object(integrations, "osm_geocode", side_effect=AssertionError("No external lookup expected")), \
             patch.object(integrations, "wikidata_search", side_effect=AssertionError("No external lookup expected")):
            form_result = integrations.geocode(session, {"q": "Старая Линза", "mode": "search"})
            self.assertTrue(form_result["items"], "The existing local object must resolve without a provider")
            tools = assistant_tools.Tools(session, {}, "Найди объект Старая Линза", 0)
            result = tools.execute("find_place", {"query": "Старая Линза"})
            self.assertEqual(result, form_result)
            self.assertEqual(result["items"][0]["source"], "gazetteer")
            remember.assert_called_with(session["id"], result["items"])
