"""Numerical fixtures for the S5P handler; no provider/model/DB substitutes."""

from pathlib import Path
import tempfile
import time
import unittest

import numpy as np
from netCDF4 import Dataset

from netcdf_subset import prepare_resource
from preparation_errors import PreparationError


def fixture(path, *, wrap=False, missing=False):
    with Dataset(path, "w") as root:
        root.title = "Packed SO2 fixture"
        root.history = "Original scientific history"
        root.createDimension("scalar", 1)
        one = root.createVariable("constant", "i4", ("scalar",))
        one[:] = [12]
        group = root.createGroup("PRODUCT")
        group.title = "Scientific product"
        for name, length in (("time", None), ("scanline", 6), ("ground_pixel", 7), ("corner", 4)):
            group.createDimension(name, length)
        clock = group.createVariable("time", "i8", ("time",))
        clock.units = "seconds since 2010-01-01"
        clock[:] = [100, 200]
        lat = group.createVariable("latitude", "f4", ("time", "scanline", "ground_pixel"), fill_value=-999)
        lon = group.createVariable("longitude", "f4", lat.dimensions, fill_value=-999)
        yy = np.broadcast_to(np.arange(6)[None, :, None], (2, 6, 7)).copy().astype("f4")
        xx = np.broadcast_to(np.arange(7)[None, None, :], (2, 6, 7)).copy().astype("f4")
        if wrap:
            xx = (178 + xx + 180) % 360 - 180
        yy[1, 2, 2] = -999
        xx[0, 3, 3] = np.nan
        lat[:] = yy
        lon[:] = xx
        lat.units, lon.units = "degrees_north", "degrees_east"
        if not missing:
            so2 = group.createVariable("sulfurdioxide_total_vertical_column", "i2", lat.dimensions,
                                       fill_value=-32768, zlib=True, complevel=3, shuffle=False)
            so2.set_auto_maskandscale(False)
            so2.scale_factor = np.float32(.001)
            so2.add_offset = np.float32(-.1)
            so2.units = "mol m-2"
            so2.valid_range = np.array([-1000, 1000], dtype="i2")
            so2[:] = np.arange(84, dtype="i2").reshape(2, 6, 7) - 42
        qa = group.createVariable("qa_value", "u1", lat.dimensions, fill_value=255)
        qa.scale_factor = np.float32(.01)
        qa.set_auto_maskandscale(False)
        qa[:] = np.arange(84, dtype="u1").reshape(2, 6, 7) % 5
        support = group.createGroup("SUPPORT_DATA")
        bounds = support.createVariable("latitude_bounds", "f4", (*lat.dimensions, "corner"), fill_value=-999)
        bounds[:] = np.broadcast_to(yy[..., None], (2, 6, 7, 4))
        lat.bounds = "/PRODUCT/SUPPORT_DATA/latitude_bounds"
        retained = support.createVariable("without_fill", "u1", lat.dimensions, fill_value=False)
        retained[:] = np.arange(84, dtype="u1").reshape(2, 6, 7)
        corners = support.createVariable("corners", "f4", ("ground_pixel", "corner", "time", "scanline"), fill_value=-1)
        corners[:] = np.arange(7 * 4 * 2 * 6).reshape(7, 4, 2, 6)
        label = support.createVariable("label", str)
        label[...] = "retain variable-length text"


class NetCDFSubsetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.source = self.directory / "source.nc"
        self.output = self.directory / "subset.nc"
        fixture(self.source)
        self.geometry = {"type": "Polygon", "coordinates": [[[1, 1], [4, 1], [4, 4], [1, 1]]]}
        self.resource = {"product": "sentinel-5p-so2", "asset": "so2", "operation": "crop",
                         "href": str(self.source), "geometry": self.geometry}
        self.limits = {"max_source_bytes": 10_000_000, "max_output_bytes": 20_000_000,
                       "max_pixels": 1_000_000, "max_memory_bytes": 16 * 1024 * 1024,
                       "deadline": time.monotonic() + 30}

    def run_subset(self):
        return prepare_resource(self.resource, self.output, self.limits)

    def test_packed_values_geometry_qa_groups_time_and_attributes(self):
        result = self.run_subset()
        self.assertEqual(result["status"], "ready")
        self.assertTrue(result["sha256"])
        meta = result["metadata"]
        self.assertEqual(meta["index_ranges"], {"time": [0, 2], "scanline": [1, 5], "ground_pixel": [1, 5]})
        self.assertFalse(meta["qa_filter_applied"])
        self.assertEqual(meta["mask_rule"], "pixel_center_in_polygon_including_boundary")
        with Dataset(self.source) as original, Dataset(self.output) as prepared:
            original.set_auto_maskandscale(False)
            prepared.set_auto_maskandscale(False)
            self.assertEqual(prepared.title, original.title)
            self.assertEqual(prepared.history, original.history)
            src, dst = original["PRODUCT"], prepared["PRODUCT"]
            self.assertTrue(dst.dimensions["time"].isunlimited())
            np.testing.assert_array_equal(src["time"][:], dst["time"][:])
            self.assertEqual(dst["time"].units, src["time"].units)
            mask = dst["sputnik_aoi_mask"][:].astype(bool)
            self.assertTrue(mask[0, 0, 0])  # exact vertex is included
            self.assertFalse(mask[0, 3, 0])  # bounding rectangle is not the polygon
            self.assertFalse(mask[1, 1, 1])  # missing latitude
            self.assertFalse(mask[0, 2, 2])  # NaN longitude
            for name in ("sulfurdioxide_total_vertical_column", "qa_value"):
                a, b = src[name], dst[name]
                self.assertEqual(a.dtype, b.dtype)
                self.assertEqual(a.ncattrs(), b.ncattrs())
                for key in a.ncattrs():
                    np.testing.assert_array_equal(a.getncattr(key), b.getncattr(key))
                expected = a[:, 1:5, 1:5]
                actual = b[:]
                np.testing.assert_array_equal(actual[mask], expected[mask])
                self.assertTrue(np.all(actual[~mask] == a.getncattr("_FillValue")))
            self.assertTrue(np.any(dst["qa_value"][:][mask] == 0))  # no QA filtering
            for name in ("latitude", "longitude"):
                np.testing.assert_array_equal(dst[name][:], src[name][:, 1:5, 1:5])
            a, b = src["SUPPORT_DATA"], dst["SUPPORT_DATA"]
            np.testing.assert_array_equal(b["latitude_bounds"][:], a["latitude_bounds"][:, 1:5, 1:5, :])
            np.testing.assert_array_equal(b["without_fill"][:], a["without_fill"][:, 1:5, 1:5])
            self.assertNotIn("_FillValue", b["without_fill"].ncattrs())
            self.assertIn("/PRODUCT/SUPPORT_DATA/without_fill", meta["mask_only_variables"])
            expected = a["corners"][1:5, :, :, 1:5]
            expanded = mask.transpose(2, 0, 1)[:, None, :, :]
            np.testing.assert_array_equal(b["corners"][:], np.where(expanded, expected, -1))
            self.assertEqual(b["label"][...], a["label"][...])
            np.testing.assert_array_equal(prepared["constant"][:], original["constant"][:])
            self.assertEqual(dst["sulfurdioxide_total_vertical_column"].filters()["complevel"], 3)
            self.assertFalse(dst["sulfurdioxide_total_vertical_column"].filters()["shuffle"])
        self.assertEqual(list(self.directory.glob("s5p-source-*")), [])

    def test_empty_is_not_a_ready_file(self):
        self.resource["geometry"] = {"type": "Polygon", "coordinates": [[[50, 50], [51, 50], [51, 51], [50, 51], [50, 50]]]}
        result = self.run_subset()
        self.assertEqual(result["status"], "empty")
        self.assertFalse(self.output.exists())
        self.assertEqual(result["bytes"], 0)
        self.assertEqual(list(self.directory.glob("s5p-source-*")), [])

    def test_longitude_wrap_and_boundary_centers(self):
        fixture(self.source, wrap=True)
        self.resource["geometry"] = {"type": "Polygon", "coordinates": [[[179, 1], [181, 1], [181, 4], [179, 4], [179, 1]]]}
        result = self.run_subset()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["metadata"]["index_ranges"]["ground_pixel"], [1, 4])
        with Dataset(self.output) as output:
            output.set_auto_maskandscale(False)
            np.testing.assert_array_equal(output["PRODUCT/longitude"][0, 0], [179, -180, -179])

    def test_missing_required_variables_is_explicit(self):
        fixture(self.source, missing=True)
        with self.assertRaises(PreparationError) as error:
            self.run_subset()
        self.assertEqual(error.exception.code, "missing_variables")
        self.assertFalse(self.output.exists())

    def test_resource_pixel_memory_disk_source_and_time_limits(self):
        for key, value, code in (("max_pixels", 1, "pixel_limit"),
                                 ("max_memory_bytes", 1024, "memory_limit"),
                                 ("max_source_bytes", 1, "source_limit"),
                                 ("max_output_bytes", self.source.stat().st_size + 1, "disk_limit"),
                                 ("deadline", time.monotonic() - 1, "timeout")):
            with self.subTest(key=key):
                limits = {**self.limits, key: value}
                with self.assertRaises(PreparationError) as error:
                    prepare_resource(self.resource, self.output, limits)
                self.assertEqual(error.exception.code, code)
                self.assertFalse(self.output.exists())
                self.assertEqual(list(self.directory.glob("s5p-source-*")), [])

    def test_wrong_product_and_geometry_are_rejected(self):
        with self.assertRaises(PreparationError):
            prepare_resource({**self.resource, "product": "srtm"}, self.output, self.limits)
        with self.assertRaises(PreparationError):
            prepare_resource({**self.resource, "geometry": {"type": "MultiPolygon", "coordinates": []}}, self.output, self.limits)


if __name__ == "__main__":
    unittest.main()
