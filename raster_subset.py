"""Lossless grid-preserving raster subset, bounded and written in small blocks."""

import math
from pathlib import Path

import numpy as np
import rasterio
from rasterio.windows import Window, transform as window_transform
from pyproj import Transformer
from shapely import intersects_xy
from shapely.geometry import shape

from preparation_errors import PreparationError
from preparation_io import checksum, check_limits
from preparation_range import RangeSource


def _number(value):
    return str(value) if isinstance(value, float) and not math.isfinite(value) else value


def _grid(dataset):
    return {"crs": dataset.crs.to_string() if dataset.crs else None, "transform": list(dataset.transform)[:6],
            "width": dataset.width, "height": dataset.height, "count": dataset.count,
            "dtype": list(dataset.dtypes), "nodata": [_number(v) for v in dataset.nodatavals],
            "scale": list(dataset.scales), "offset": list(dataset.offsets), "units": list(dataset.units)}


def _centres_inside(src, window, inverse, polygon):
    """Classify native pixel centres against the original geographic polygon.

    A straight WGS84 edge is generally curved in the source CRS. Transforming
    only polygon vertices and rasterizing their projected chords is incorrect.
    Coordinates are transformed here; raster values and grids never are.
    """
    columns = window.col_off + np.arange(int(window.width), dtype="float64") + .5
    rows = window.row_off + np.arange(int(window.height), dtype="float64") + .5
    xs, ys = np.meshgrid(src.transform.c + columns*src.transform.a,
                         src.transform.f + rows*src.transform.e)
    longitude, latitude = inverse.transform(xs, ys)
    finite = np.isfinite(longitude) & np.isfinite(latitude)
    return finite & intersects_xy(polygon, np.where(finite,longitude,0), np.where(finite,latitude,0))


def _blocks(window, side):
    for y in range(0,int(window.height),side):
        for x in range(0,int(window.width),side):
            yield Window(window.col_off+x,window.row_off+y,min(side,window.width-x),min(side,window.height-y))


def _candidate_window(src, polygon):
    # The AOI lies inside its geographic bbox. Densify that bbox's curved
    # projected boundary, then add a two-native-pixel guard. This envelope is
    # used only to bound coordinate scanning, never as the scientific mask.
    forward = Transformer.from_crs("EPSG:4326",src.crs,always_xy=True)
    bounds = forward.transform_bounds(*polygon.bounds,densify_pts=2048)
    if not all(math.isfinite(value) for value in bounds) or bounds[0]>=bounds[2] or bounds[1]>=bounds[3]:
        raise PreparationError("unsupported_geometry", "Проекция области не имеет безопасных конечных границ; доступен оригинал.")
    left = max(0,math.floor((bounds[0]-src.transform.c)/src.transform.a)-2)
    right = min(src.width,math.ceil((bounds[2]-src.transform.c)/src.transform.a)+2)
    top = max(0,math.floor((bounds[3]-src.transform.f)/src.transform.e)-2)
    bottom = min(src.height,math.ceil((bounds[1]-src.transform.f)/src.transform.e)+2)
    return None if right<=left or bottom<=top else Window(left,top,right-left,bottom-top)


def prepare_resource(resource, destination, limits):
    destination = Path(destination)
    geometry = resource.get("geometry")
    if not geometry or geometry.get("type") != "Polygon":
        raise PreparationError("unsupported_geometry", "Для обрезки нужен полигон участка.")
    xs = [p[0] for ring in geometry["coordinates"] for p in ring]
    if min(xs) < -180 or max(xs) > 180 or max(xs) - min(xs) > 180:
        raise PreparationError("unsupported_geometry", "Обрезка растра через линию перемены дат пока не поддержана; доступен оригинал.")
    range_source = None
    try:
        href = resource["href"]
        if str(href).startswith(("https://", "http://")):
            range_source = RangeSource(href, limits)
            source_bytes = range_source.size
            href = range_source.filename
        else:
            source_bytes = Path(href).stat().st_size
            if source_bytes > limits["max_source_bytes"]:
                raise PreparationError("source_limit", "Исходный файл превышает лимит загрузки.")
        with rasterio.Env(GDAL_CACHEMAX=min(64 * 1024 * 1024, limits["max_memory_bytes"] // 4), GDAL_TIFF_INTERNAL_MASK=True):
            with rasterio.open(href, **({"opener": range_source.opener} if range_source else {})) as src:
                if not src.crs or src.transform.is_identity:
                    raise PreparationError("unsupported_grid", "В исходнике нет поддержанной геопривязки.")
                if src.transform.b or src.transform.d or src.transform.a<=0 or src.transform.e>=0:
                    raise PreparationError("unsupported_grid", "Поворотная сетка пока не поддержана; доступен оригинал.")
                if len(set(src.dtypes)) != 1:
                    raise PreparationError("unsupported_dtype", "Разные типы каналов этого файла пока не поддержаны.")
                polygon = shape(geometry)
                if not polygon.is_valid or polygon.is_empty:
                    raise PreparationError("unsupported_geometry", "Некорректный полигон области.")
                inverse = Transformer.from_crs(src.crs,"EPSG:4326",always_xy=True)
                window = _candidate_window(src,polygon)
                if window is None:
                    return {"status": "empty", "metadata": {"operation": "crop", "reason": "no_intersection"}, "warnings": []}
                width, height = int(window.width), int(window.height)
                if width * height * src.count > limits["max_pixels"]:
                    raise PreparationError("pixel_limit", "Область превышает лимит пикселей подготовки.")
                working_bytes = src.count * (np.dtype(src.dtypes[0]).itemsize + 1) * 4 + 96
                if working_bytes > limits["max_memory_bytes"]:
                    raise PreparationError("memory_limit", "Даже один пиксель всех каналов превышает лимит памяти.")
                block_side = min(256,max(1,int(math.sqrt(limits["max_memory_bytes"]/working_bytes))))
                # Coordinate-only pass finds the minimal source-grid rectangle
                # containing AOI pixel centres, without reading image arrays.
                min_x,min_y,max_x,max_y = src.width,src.height,-1,-1
                for block in _blocks(window,block_side):
                    check_limits(limits)
                    inside = _centres_inside(src,block,inverse,polygon)
                    rows,columns = np.nonzero(inside)
                    if len(rows):
                        min_x=min(min_x,int(block.col_off+columns.min()));max_x=max(max_x,int(block.col_off+columns.max()))
                        min_y=min(min_y,int(block.row_off+rows.min()));max_y=max(max_y,int(block.row_off+rows.max()))
                if max_x<min_x:
                    return {"status":"empty","metadata":{"operation":"crop","reason":"no_centres_in_area"},"warnings":[]}
                window=Window(min_x,min_y,max_x-min_x+1,max_y-min_y+1)
                width,height=int(window.width),int(window.height)
                raw_bytes = width * height * (np.dtype(src.dtypes[0]).itemsize * src.count + 1)
                available = limits["max_output_bytes"]
                if raw_bytes + 65536 > available:
                    raise PreparationError("disk_limit", "Для исходника и результата недостаточно временного места.")
                profile = src.profile.copy()
                profile.update(driver="GTiff", width=width, height=height, transform=window_transform(window, src.transform),
                               compress="deflate", tiled=True, blockxsize=256, blockysize=256, BIGTIFF="IF_SAFER")
                # Driver-specific source settings can be invalid for a small window.
                profile.pop("photometric", None)
                valid_count = 0
                with rasterio.open(destination, "w", **profile) as dst:
                    dst.update_tags(**src.tags())
                    dst.scales, dst.offsets = src.scales, src.offsets
                    dst.colorinterp = src.colorinterp
                    for band in range(1, src.count + 1):
                        if src.descriptions[band - 1]:
                            dst.set_band_description(band, src.descriptions[band - 1])
                        if src.units[band - 1]:
                            dst.set_band_unit(band, src.units[band - 1])
                        dst.update_tags(band, **src.tags(band))
                        for ns in src.tag_namespaces(band):
                            if ns not in ("IMAGE_STRUCTURE", "DERIVED_SUBDATASETS"):
                                dst.update_tags(band, ns=ns, **src.tags(band, ns=ns))
                        try:
                            dst.write_colormap(band, src.colormap(band))
                        except ValueError:
                            pass
                    for ns in src.tag_namespaces():
                        if ns not in ("IMAGE_STRUCTURE", "DERIVED_SUBDATASETS"):
                            dst.update_tags(ns=ns, **src.tags(ns=ns))
                    for y in range(0, height, block_side):
                        for x in range(0, width, block_side):
                            check_limits(limits, path=destination)
                            block = Window(x, y, min(block_side, width-x), min(block_side, height-y))
                            source_window = Window(window.col_off+x, window.row_off+y, block.width, block.height)
                            data = src.read(window=source_window)
                            masks = src.read_masks(window=source_window)
                            if any(not np.array_equal(masks[0], mask) for mask in masks[1:]):
                                raise PreparationError("unsupported_mask", "Различающиеся маски каналов этого файла требуют отдельного профиля; доступен оригинал.")
                            inside = _centres_inside(src,source_window,inverse,polygon)
                            mask = (masks[0] > 0) & inside
                            valid_count += int(mask.sum())
                            dst.write(data, window=block)
                            dst.write_mask(mask.astype("uint8") * 255, window=block)
                check_limits(limits, path=destination)
                if valid_count == 0:
                    destination.unlink(missing_ok=True)
                    return {"status": "empty", "metadata": {"operation": "crop", "reason": "no_valid_centres"}, "warnings": []}
                with rasterio.open(destination) as out:
                    output_grid = _grid(out)
                return {"status": "ready", "path": str(destination), "bytes": destination.stat().st_size,
                        "sha256": checksum(destination), "warnings": [], "metadata": {
                            "operation": "crop", "handler": "cog", "handler_version": "2",
                            "mask_rule": "source_mask AND native_pixel_centre inverse-transformed to EPSG:4326 intersects original Polygon; boundary included",
                            "envelope_method": "WGS84 bbox boundary densified to 2048 points per edge; two-native-pixel guard; coordinate-only pass trims to included centres",
                            "source_grid": _grid(src), "output_grid": output_grid,
                            "window": [int(window.col_off), int(window.row_off), width, height],
                            "valid_pixels": valid_count, "source_bytes": source_bytes,
                            "source_download": "bounded_http_ranges" if range_source else "local_fixture",
                            "transfer_bytes": range_source.transferred if range_source else source_bytes,
                            "range_requests": range_source.requests if range_source else 0,
                            "source_etag": range_source.etag if range_source else None,
                            "profile_interpretation": resource.get("profile_interpretation", {}),
                            "source_asset_metadata": resource.get("source_asset_metadata", {}),
                            "interpretation_note": "Embedded TIFF scale/offset/units are retained as source_grid. Provider/profile interpretation is recorded separately and is not applied to raw values.",
                            "values": "unscaled; all source bands retained; no resampling"}}
    except PreparationError:
        destination.unlink(missing_ok=True)
        raise
    except (OSError, ValueError, rasterio.errors.RasterioError):
        destination.unlink(missing_ok=True)
        if range_source and range_source.error:
            raise range_source.error from None
        raise PreparationError("raster_error", "Не удалось безопасно прочитать и обрезать растр.", True) from None
