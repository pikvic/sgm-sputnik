"""Explicit live-product numerical acceptance; not a fixture unit test.

Usage from sputnik: python tests/live_netcdf_acceptance.py --source <complete.nc>
The source is one fully downloaded MPC SO2 NetCDF. No SAS URLs are persisted.
"""

import argparse
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from netCDF4 import Dataset
from shapely import intersects_xy
from shapely.geometry import Polygon

from netcdf_subset import prepare_resource
from preparation_io import checksum


def groups(group):
    yield group
    for sub in group.groups.values():
        yield from groups(sub)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args()
    source_path, output_path = Path(args.source), Path(args.output)
    assert source_path.stat().st_size == 10845334, "Expected the complete documented MPC NRTI granule"
    with Dataset(source_path) as source:
        lat = np.asarray(source["PRODUCT/latitude"][:])
        lon = np.asarray(source["PRODUCT/longitude"][:])
        center = [float(lon[0, 5, 220]), float(lat[0, 5, 220])]
    west, east, south, north = center[0] - 1, center[0] + 1, center[1] - .2, center[1] + .2
    geometry = {"type": "Polygon", "coordinates": [[[west, south], [east, south], [east, north], [west, south]]]}
    resource = {"product": "sentinel-5p-so2", "asset": "so2", "operation": "crop", "href": str(source_path), "geometry": geometry}
    result = prepare_resource(resource, output_path, {"max_source_bytes": 16 * 1024 * 1024,
                              "max_output_bytes": 64 * 1024 * 1024, "max_pixels": 1_000_000,
                              "max_memory_bytes": 128 * 1024 * 1024, "deadline": time.monotonic() + 180})
    assert result["status"] == "ready"
    metadata = result["metadata"]
    ranges = metadata["index_ranges"]
    spatial = ("time", "scanline", "ground_pixel")
    slices = tuple(slice(*ranges[name]) for name in spatial)
    checks = {"groups": 0, "variables": 0, "attributes": 0, "raw_values": 0}
    with Dataset(source_path) as source, Dataset(output_path) as output:
        source.set_auto_maskandscale(False)
        output.set_auto_maskandscale(False)
        source.set_auto_chartostring(False)
        output.set_auto_chartostring(False)
        a = source["PRODUCT/latitude"][slices]
        b = source["PRODUCT/longitude"][slices]
        expected_mask = intersects_xy(Polygon(geometry["coordinates"][0]), b, a)
        mask = output[metadata["spatial_mask"]][:].astype(bool)
        np.testing.assert_array_equal(mask, expected_mask)
        assert mask.any() and (~mask).any(), "Actual polygon subset must include and exclude observations"
        spatial_keys = tuple((d.group().path, d.name) for d in source["PRODUCT/latitude"].get_dims())
        for group in groups(source):
            target = output if group.path == "/" else output[group.path]
            checks["groups"] += 1
            for name in group.ncattrs():
                if name in ("_NCProperties", "_SuperblockVersion", "_IsNetcdf4"):
                    continue
                np.testing.assert_array_equal(group.getncattr(name), target.getncattr(name))
                checks["attributes"] += 1
            for name, variable in group.variables.items():
                copied = target[name]
                keys = tuple((d.group().path, d.name) for d in variable.get_dims())
                original_slice = tuple(slice(*ranges[key[1]]) if key in spatial_keys else slice(None) for key in keys)
                expected = variable[original_slice] if original_slice else variable[...]
                has_spatial = all(key in keys for key in spatial_keys)
                geolocation = name in ("latitude", "longitude", "latitude_bounds", "longitude_bounds")
                if has_spatial and not geolocation and "_FillValue" in variable.ncattrs():
                    ordered = sorted(range(3), key=lambda index: keys.index(spatial_keys[index]))
                    shaped = [1] * variable.ndim
                    for index in ordered:
                        shaped[keys.index(spatial_keys[index])] = mask.shape[index]
                    expected = np.where(mask.transpose(ordered).reshape(shaped), expected, variable.getncattr("_FillValue"))
                actual = copied[:] if copied.ndim else copied[...]
                assert copied.dtype == variable.dtype
                assert set(copied.ncattrs()) == set(variable.ncattrs())
                for attribute in variable.ncattrs():
                    np.testing.assert_array_equal(variable.getncattr(attribute), copied.getncattr(attribute))
                    checks["attributes"] += 1
                np.testing.assert_array_equal(actual, expected)
                checks["variables"] += 1
                checks["raw_values"] += int(np.size(expected))
        qa_source = source["PRODUCT/qa_value"][slices]
        qa_output = output["PRODUCT/qa_value"][:]
        np.testing.assert_array_equal(qa_source[mask], qa_output[mask])
        np.testing.assert_array_equal(source["PRODUCT/time"][:], output["PRODUCT/time"][:])
    report = {"provider": "Microsoft Planetary Computer", "collection": "sentinel-5p-l2-netcdf", "asset": "so2",
              "item_id": "S5P_L2_SO2____20261130T101052_20261130T101552_47315", "full_source_download_bytes": source_path.stat().st_size,
              "source_sha256": checksum(source_path), "output_bytes": result["bytes"], "output_sha256": result["sha256"],
              "geometry": geometry, "metadata": metadata, "checks": checks, "status": "passed",
              "fixture": False, "qa_threshold_applied": False, "all_variables_and_attributes_compared": True,
              "download_note": "Complete HTTP200 source downloaded with16MiB cap; handler numerical run reads that unchanged local file."}
    Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("item_id", "full_source_download_bytes", "output_bytes", "checks", "status")}), flush=True)


if __name__ == "__main__":
    main()
