"""Bounded, packed-value-preserving Sentinel-5P spatial subset.

No QA threshold, resampling, reprojection or numerical scale conversion is
applied. The explicit spatial mask is authoritative, also for variables whose
original encoding has no FillValue. Latitude/longitude remain the real source
coordinates, including outside-AOI cells of the enclosing index rectangle.
"""

from itertools import product
import json
import os
from pathlib import Path
import tempfile

import numpy as np
from netCDF4 import Dataset
from shapely import intersects_xy
from shapely.geometry import Polygon

from preparation_errors import PreparationError
from preparation_io import check_limits, checksum, download_source

VERSION = "1"
SPATIAL_NAMES = ("time", "scanline", "ground_pixel")


def _netcdf_path(path):
    # The Windows netCDF C library cannot open some absolute Unicode paths.
    # A relative ASCII path denotes the same trusted worker-owned file without
    # allocating the complete NetCDF into a memory buffer.
    if os.name == "nt":
        try:
            relative = os.path.relpath(path)
            if relative.isascii():
                return relative
        except ValueError:  # A fixture may be on a different Windows drive.
            pass
    return str(path)


def _groups(group):
    yield group
    for child in group.groups.values():
        yield from _groups(child)


def _dim_key(dim):
    return dim.group().path, dim.name


def _keys(variable):
    return tuple(_dim_key(dim) for dim in variable.get_dims())


def _coordinates(source):
    candidates = []
    for group in _groups(source):
        lat, lon = group.variables.get("latitude"), group.variables.get("longitude")
        if lat is not None and lon is not None and lat.dimensions == SPATIAL_NAMES:
            if lat.shape != lon.shape or _keys(lat) != _keys(lon):
                raise PreparationError("invalid_geolocation", "Размерности широты и долготы не совпадают.")
            candidates.append((lat, lon))
    if len(candidates) != 1:
        raise PreparationError("unsupported_geolocation", "Нужна однозначная геолокация time/scanline/ground_pixel.")
    return candidates[0]


def _polygon(geometry):
    from search_query import clean_geometry
    try:
        geometry = clean_geometry(geometry)
        polygon = Polygon(geometry["coordinates"][0])
    except (ValueError, KeyError, TypeError):
        raise PreparationError("invalid_geometry", "Некорректная область пространственной выборки.") from None
    if polygon.bounds[2] - polygon.bounds[0] > 180:
        raise PreparationError("unsupported_geometry", "Для перехода через 180° задайте непрерывный полигон долгот.")
    return polygon


def _geovalues(variable, slices):
    raw = np.asarray(variable[slices])
    valid = np.isfinite(raw)
    for name in ("_FillValue", "missing_value"):
        if name in variable.ncattrs():
            for value in np.asarray(variable.getncattr(name)).flat:
                valid &= raw != value
    values = raw.astype(np.float64)
    values *= float(getattr(variable, "scale_factor", 1))
    values += float(getattr(variable, "add_offset", 0))
    return values, valid


def _mask(lat, lon, slices, polygon):
    latitude, valid = _geovalues(lat, slices)
    longitude, lon_valid = _geovalues(lon, slices)
    valid &= lon_valid & np.isfinite(latitude) & np.isfinite(longitude) & (np.abs(latitude) <= 90)
    reference = (polygon.bounds[0] + polygon.bounds[2]) / 2
    longitude += np.rint((reference - longitude) / 360) * 360
    return valid & intersects_xy(polygon, longitude, latitude)


def _blocks(shape, itemsize, budget):
    """Yield n-dimensional slabs with a bounded raw payload."""
    if not shape:
        yield ()
        return
    if any(n == 0 for n in shape):
        return
    sizes = list(shape)
    while np.prod(sizes, dtype=object) * max(itemsize, 1) > budget:
        axis = max(range(len(sizes)), key=lambda a: sizes[a])
        if sizes[axis] <= 1:
            raise PreparationError("memory_limit", "Один элемент переменной превышает лимит памяти.")
        sizes[axis] = max(1, (sizes[axis] + 1) // 2)
    for starts in product(*(range(0, n, block) for n, block in zip(shape, sizes))):
        yield tuple(slice(start, min(start + block, n)) for start, block, n in zip(starts, sizes, shape))


def _window(lat, lon, polygon, limits, budget):
    if np.prod(lat.shape, dtype=object) > limits["max_pixels"]:
        raise PreparationError("pixel_limit", "Число наблюдений NetCDF превышает лимит профиля.")
    minimum = [lat.shape[1], lat.shape[2]]
    maximum = [-1, -1]
    included = 0
    # Keep all time coordinates. Scan all observations, but never allocate a
    # swath-sized latitude/longitude/mask array.
    rows = max(1, min(lat.shape[1], budget // max(1, lat.shape[2] * 64)))
    for instant in range(lat.shape[0]):
        for start in range(0, lat.shape[1], rows):
            check_limits(limits)
            slices = (slice(instant, instant + 1), slice(start, min(start + rows, lat.shape[1])), slice(None))
            inside = _mask(lat, lon, slices, polygon)
            hits = np.nonzero(inside)
            included += int(np.count_nonzero(inside))
            if len(hits[0]):
                minimum[0] = min(minimum[0], start + int(hits[1].min()))
                minimum[1] = min(minimum[1], int(hits[2].min()))
                maximum[0] = max(maximum[0], start + int(hits[1].max()))
                maximum[1] = max(maximum[1], int(hits[2].max()))
    return ((0, lat.shape[0]), (minimum[0], maximum[0] + 1), (minimum[1], maximum[1] + 1)), included


def _copy_attrs(source, destination, *, variable=False):
    # netCDF/HDF5 generates this implementation attribute for the new file.
    excluded = {"_FillValue"} if variable else {"_NCProperties", "_SuperblockVersion", "_IsNetcdf4"}
    attrs = {key: source.getncattr(key) for key in source.ncattrs() if key not in excluded}
    if attrs:
        destination.setncatts(attrs)


def _encoding(variable, shape):
    filters = variable.filters() or {}
    if any(filters.get(key) for key in ("szip", "zstd", "bzip2", "blosc")):
        raise PreparationError("unsupported_encoding", "Фильтр сжатия NetCDF не поддержан текущим профилем.")
    kwargs = {"fill_value": variable.getncattr("_FillValue") if "_FillValue" in variable.ncattrs() else False}
    if filters.get("zlib"):
        kwargs.update(zlib=True, complevel=filters.get("complevel", 4), shuffle=filters.get("shuffle", True))
    if filters.get("fletcher32"):
        kwargs["fletcher32"] = True
    chunks = variable.chunking()
    if isinstance(chunks, list) and shape:
        kwargs["chunksizes"] = tuple(max(1, min(n or 1, c)) for n, c in zip(shape, chunks))
    if variable.endian() in ("little", "big") and np.dtype(variable.dtype).kind not in "SO":
        kwargs["endian"] = variable.endian()
    return kwargs


def _copy_file(source, destination, lat, lon, ranges, polygon, resource, limits, source_bytes, budget):
    spatial_keys = _keys(lat)
    variable_count = sum(len(group.variables) for group in _groups(source))
    selected = dict(zip(spatial_keys, ranges))
    geo_paths = {lat.group().path + "/" + lat.name, lon.group().path + "/" + lon.name}
    for coordinate in (lat, lon):
        bounds = getattr(coordinate, "bounds", None)
        if isinstance(bounds, str):
            path = bounds if bounds.startswith("/") else coordinate.group().path.rstrip("/") + "/" + bounds
            try:
                variable = source[path]
                geo_paths.add(variable.group().path + "/" + variable.name)
            except (KeyError, IndexError):
                pass  # Preserve an already-unresolved source attribute verbatim.
    metadata = {"operation": "crop", "handler": "s5p_netcdf", "handler_version": VERSION,
                "mask_rule": "pixel_center_in_polygon_including_boundary", "qa_filter_applied": False,
                "resampling": False, "packed_values_preserved": True, "geometry": resource["geometry"],
                "input_dimensions": dict(zip(SPATIAL_NAMES, map(int, lat.shape))),
                "index_ranges": {name: list(bounds) for name, bounds in zip(SPATIAL_NAMES, ranges)},
                "masked_variables": [], "mask_only_variables": [], "variables_copied": 0,
                "geolocation_preserved": True}
    with Dataset(_netcdf_path(destination), "w", format="NETCDF4") as output:
        group_map = {"/": output}
        for source_group in _groups(source):
            if source_group.path != "/":
                group_map[source_group.path] = group_map[source_group.parent.path].createGroup(source_group.name)
            target_group = group_map[source_group.path]
            _copy_attrs(source_group, target_group)
            for name, dimension in source_group.dimensions.items():
                begin, end = selected.get(_dim_key(dimension), (0, len(dimension)))
                target_group.createDimension(name, None if dimension.isunlimited() else end - begin)
            for name, variable in source_group.variables.items():
                check_limits(limits)
                variable.set_auto_maskandscale(False)
                variable.set_auto_chartostring(False)
                keys = _keys(variable)
                offsets = [selected.get(key, (0, size))[0] for key, size in zip(keys, variable.shape)]
                shape = tuple(selected.get(key, (0, size))[1] - offset for key, size, offset in zip(keys, variable.shape, offsets))
                datatype = str if variable.dtype is str else variable.datatype
                if datatype is not str and not isinstance(datatype, np.dtype):
                    raise PreparationError("unsupported_datatype", "Пользовательские типы NetCDF требуют отдельного профиля.")
                target = target_group.createVariable(name, datatype, variable.dimensions, **_encoding(variable, shape))
                target.set_auto_maskandscale(False)
                target.set_auto_chartostring(False)
                if hasattr(variable, "set_var_chunk_cache") and np.dtype(variable.dtype).kind not in "SO":
                    # Source and destination each get a fraction of the total
                    # native cache budget, rather than a default cache per var.
                    cache = max(1024, min(1024 * 1024, limits["max_memory_bytes"] // (8 * max(1, variable_count))))
                    variable.set_var_chunk_cache(size=cache, nelems=1009, preemption=0.5)
                    target.set_var_chunk_cache(size=cache, nelems=1009, preemption=0.5)
                _copy_attrs(variable, target, variable=True)
                path = source_group.path + "/" + name
                spatial = all(key in keys for key in spatial_keys)
                mask_data = spatial and path not in geo_paths
                fill = variable.getncattr("_FillValue") if "_FillValue" in variable.ncattrs() else None
                if mask_data:
                    metadata["masked_variables" if fill is not None else "mask_only_variables"].append(path)
                # Spatial masking needs two decoded coordinates and temporary
                # arrays, not merely one byte per QA value.
                element_budget = max(64 if mask_data else 1, np.dtype(variable.dtype).itemsize)
                for block in _blocks(shape, element_budget, budget):
                    check_limits(limits)
                    original = tuple(slice(part.start + offset, part.stop + offset) for part, offset in zip(block, offsets))
                    data = variable[original] if original else variable[...]
                    if mask_data and fill is not None:
                        coordinate_slices = tuple(original[keys.index(key)] for key in spatial_keys)
                        inside = _mask(lat, lon, coordinate_slices, polygon)
                        # Reorder time/scanline/ground_pixel into this variable's
                        # order, broadcasting over e.g. corner or layer axes.
                        ordered = sorted(range(3), key=lambda index: keys.index(spatial_keys[index]))
                        inside = inside.transpose(ordered)
                        mask_shape = [1] * len(shape)
                        for axis in ordered:
                            mask_shape[keys.index(spatial_keys[axis])] = original[keys.index(spatial_keys[axis])].stop - original[keys.index(spatial_keys[axis])].start
                        data = np.where(inside.reshape(mask_shape), data, fill)
                    if block:
                        target[block] = data
                    else:
                        target[...] = data
                    output.sync()
                    check_limits(limits, bytes_written=source_bytes + Path(destination).stat().st_size)
                metadata["variables_copied"] += 1
        group = group_map[lat.group().path]
        mask_name = "sputnik_aoi_mask"
        while mask_name in group.variables:
            mask_name += "_subset"
        mask_var = group.createVariable(mask_name, "u1", lat.dimensions, zlib=True, complevel=4, fill_value=False)
        mask_var.setncatts({"long_name": "Sputnik spatial subset mask", "flag_values": np.asarray([0, 1], dtype="u1"),
                           "flag_meanings": "outside_or_invalid_geolocation inside_aoi", "mask_rule": metadata["mask_rule"],
                           "qa_filter_applied": "false", "aoi_geojson": json.dumps(resource["geometry"], separators=(",", ":"))})
        out_shape = tuple(end - start for start, end in ranges)
        for block in _blocks(out_shape, 64, budget):
            original = tuple(slice(part.start + bounds[0], part.stop + bounds[0]) for part, bounds in zip(block, ranges))
            mask_var[block] = _mask(lat, lon, original, polygon).astype("u1")
            output.sync()
            check_limits(limits, bytes_written=source_bytes + Path(destination).stat().st_size)
        metadata["spatial_mask"] = (lat.group().path.rstrip("/") + "/" + mask_name)
        metadata["output_dimensions"] = dict(zip(SPATIAL_NAMES, map(int, out_shape)))
    return metadata


def prepare_resource(resource, destination, limits):
    """Create one lossless packed NetCDF subset, without any database writes."""
    if resource.get("product") != "sentinel-5p-so2" or resource.get("asset") not in ("so2", None):
        raise PreparationError("unsupported_operation", "Этот обработчик предназначен только для Sentinel‑5P SO₂.")
    polygon = _polygon(resource.get("geometry"))
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    budget = min(8 * 1024 * 1024, int(limits["max_memory_bytes"]) // 16)
    if budget < 64 * 1024:
        raise PreparationError("memory_limit", "Недостаточен лимит памяти обработчика NetCDF.")
    check_limits(limits)
    temporary = tempfile.NamedTemporaryFile(prefix="s5p-source-", suffix=".nc", dir=destination.parent, delete=False)
    source_path = Path(temporary.name)
    temporary.close()
    try:
        source_bytes = download_source(resource, source_path, limits)
        with Dataset(_netcdf_path(source_path), "r") as source:
            variable_count = sum(len(group.variables) for group in _groups(source))
            cache = max(1024, min(1024 * 1024, limits["max_memory_bytes"] // (8 * max(1, variable_count))))
            for group in _groups(source):
                group.set_auto_maskandscale(False)
                for variable in group.variables.values():
                    chunks = variable.chunking()
                    if isinstance(chunks, list) and np.prod(chunks, dtype=object) * max(1, np.dtype(variable.dtype).itemsize) > limits["max_memory_bytes"] // 4:
                        raise PreparationError("memory_limit", "Один блок исходного NetCDF превышает лимит памяти.")
                    if np.dtype(variable.dtype).kind not in "SO":
                        variable.set_var_chunk_cache(size=cache, nelems=1009, preemption=0.5)
            lat, lon = _coordinates(source)
            names = {name for group in _groups(source) for name in group.variables}
            if not {"qa_value", "sulfurdioxide_total_vertical_column"}.issubset(names):
                raise PreparationError("missing_variables", "В NetCDF отсутствуют обязательные переменные SO₂ или QA.")
            ranges, included = _window(lat, lon, polygon, limits, budget)
            if not included:
                return {"status": "empty", "path": None, "bytes": 0, "sha256": None,
                        "metadata": {"operation": "crop", "handler": "s5p_netcdf", "handler_version": VERSION,
                                     "mask_rule": "pixel_center_in_polygon_including_boundary", "included_observations": 0},
                        "warnings": ["В области нет центров наблюдений с корректной геолокацией."]}
            metadata = _copy_file(source, destination, lat, lon, ranges, polygon, resource, limits, source_bytes, budget)
            metadata["included_observations"] = included
            metadata["source_bytes"] = source_bytes
        check_limits(limits, path=destination)
        return {"status": "ready", "path": str(destination), "bytes": destination.stat().st_size,
                "sha256": checksum(destination), "metadata": metadata,
                "warnings": ["QA сохранено без пороговой фильтрации. Применяйте явную пространственную маску ко всем наблюдениям."]}
    except PreparationError:
        destination.unlink(missing_ok=True)
        raise
    except (OSError, ValueError, RuntimeError, TypeError, IndexError, AttributeError):
        destination.unlink(missing_ok=True)
        raise PreparationError("netcdf_error", "Не удалось сохранить пространственную выборку NetCDF без изменения исходных величин.") from None
    finally:
        source_path.unlink(missing_ok=True)
