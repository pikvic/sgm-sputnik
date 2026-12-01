"""Preparation registry. Only numerically accepted products advertise crop."""

from preparation_errors import PreparationError

HANDLER_VERSION = "2"
ACCEPTED_COG = {"sentinel-2", "landsat", "copernicus-dem", "alos-dem", "usgs-3dep",
                "esa-worldcover", "jrc-gsw", "modis-lst"}
ACCEPTED_COG.add("sentinel-1")
ACCEPTED_COG.add("aster")
NETCDF_ACCEPTED = True


def handler_version(handler):
    return "2" if handler == "cog" else "1" if handler in ("s5p_netcdf", "original") else "unsupported"


def accepted_profiles():
    result = {product: "cog" for product in ACCEPTED_COG}
    if NETCDF_ACCEPTED:
        result["sentinel-5p-so2"] = "s5p_netcdf"
    return result


def prepare_resource(resource, destination, limits):
    """Return status/path/bytes/sha256/metadata/warnings for one resource.

    resource is a server manifest entry plus ephemeral href. destination is a
    pathlib.Path inside the job root. limits contains max_source_bytes,
    max_output_bytes, max_pixels, max_memory_bytes, monotonic deadline.
    Implementations never write the database or create ZIP archives.
    """
    if resource.get("operation") == "original":
        from preparation_io import prepare_original
        return prepare_original(resource, destination, limits)
    handler = resource.get("handler") or accepted_profiles().get(resource.get("product"))
    if handler == "cog":
        from raster_subset import prepare_resource as implementation
    elif handler == "s5p_netcdf":
        from netcdf_subset import prepare_resource as implementation
    else:
        raise PreparationError("unsupported_operation", "Пространственная подготовка этого профиля пока не поддержана.")
    return implementation(resource, destination, limits)


HANDLERS = {"cog": "raster_subset.prepare_resource", "s5p_netcdf": "netcdf_subset.prepare_resource"}
