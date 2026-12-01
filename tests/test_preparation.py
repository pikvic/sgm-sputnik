"""Numerical fixtures plus isolated PostgreSQL queue/integration checks."""

from datetime import datetime, timedelta, timezone
import json
import io
from wsgiref.util import setup_testing_defaults
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window, transform as window_transform
from rasterio.warp import transform_geom
from pyproj import Transformer
from shapely.geometry import Point,shape

import package_service
import preparation_worker
from preparation_errors import PreparationError
from preparation_io import download_source
import raster_subset
import settings as cfg
import storage
from preparation_range import RangeSource
from psycopg.types.json import Jsonb


def limits(**changes):
    return {"max_source_bytes": 20_000_000, "max_output_bytes": 30_000_000, "max_pixels": 1_000_000,
            "max_memory_bytes": 2_000_000, "deadline": time.monotonic()+30, **changes}


def fixture(path, dtype="uint16", count=1, scale=1, resolution=10, categorical=False, differing_masks=False):
    transform = from_origin(500000, 4900000, resolution, resolution)
    array = np.arange(64*64, dtype=dtype).reshape(64,64)+1
    data = np.stack([array + b for b in range(count)])
    data[:,0,:] = 0
    if differing_masks:
        data[1,10:20,10:20] = 0
    with rasterio.open(path,"w",driver="GTiff",width=64,height=64,count=count,dtype=dtype,crs="EPSG:32653",
                       transform=transform,nodata=0) as dst:
        dst.write(data)
        dst.scales = tuple(scale for _ in range(count))
        dst.offsets = tuple(3.0 for _ in range(count))
        dst.update_tags(AREA_OR_POINT="Area", source="numerical-fixture")
        for b in range(1,count+1):
            dst.set_band_description(b,"measurement-"+str(b))
            dst.set_band_unit(b,"K" if scale != 1 else "1")
            dst.update_tags(b,quantity="raw measurement")
        if categorical:
            dst.write_colormap(1,{i:(i,i//2,20,255) for i in range(256)})
    # Triangle causes a real polygon mask, not a crop to bounding rectangle only.
    projected = {"type":"Polygon","coordinates":[[[500050,4899950],[500400,4899950],[500400,4899600],[500050,4899950]]]}
    return transform_geom("EPSG:32653","EPSG:4326",projected)


class RasterNumericalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
    def tearDown(self):
        self.temporary.cleanup()

    def check_subset(self, dtype="uint16", count=1, scale=1, resolution=10, categorical=False):
        source,destination = self.root/"source.tif",self.root/"out.tif"
        geometry = fixture(source,dtype,count,scale,resolution,categorical)
        result = raster_subset.prepare_resource({"href":str(source),"geometry":geometry},destination,limits())
        self.assertEqual(result["status"],"ready")
        with rasterio.open(source) as src,rasterio.open(destination) as out:
            x,y,w,h = result["metadata"]["window"]
            window=Window(x,y,w,h)
            np.testing.assert_array_equal(out.read(),src.read(window=window))
            self.assertEqual(out.dtypes,src.dtypes)
            self.assertEqual(out.crs,src.crs)
            self.assertEqual(out.transform,window_transform(window,src.transform))
            self.assertEqual(out.res,src.res)
            self.assertEqual(out.nodatavals,src.nodatavals)
            self.assertEqual(out.scales,src.scales)
            self.assertEqual(out.offsets,src.offsets)
            self.assertEqual(out.units,src.units)
            self.assertEqual(out.descriptions,src.descriptions)
            self.assertEqual(out.tags(),src.tags())
            self.assertEqual(out.tags(1),src.tags(1))
            cols,rows=np.meshgrid(np.arange(w)+.5,np.arange(h)+.5)
            longitude,latitude=Transformer.from_crs(out.crs,'EPSG:4326',always_xy=True).transform(
                out.transform.c+cols*out.transform.a,out.transform.f+rows*out.transform.e)
            polygon=shape(geometry)
            mask=np.array([polygon.intersects(Point(lon,lat)) for lon,lat in zip(longitude.flat,latitude.flat)]).reshape(h,w)
            expected=(src.read_masks(1,window=window)>0)&mask
            np.testing.assert_array_equal(out.dataset_mask()>0,expected)
            self.assertTrue(expected.any());self.assertTrue((~expected).any())
            if categorical:
                self.assertEqual(out.colormap(1),src.colormap(1))
        return result

    def test_sentinel_and_landsat_mixed_grids_values_mask_and_metadata(self):
        for resolution in (10,20,30,60):
            with self.subTest(resolution=resolution):
                self.check_subset(resolution=resolution)

    def test_categorical_colormap(self):
        self.check_subset(dtype="uint8",categorical=True)

    def test_scaled_lst_remains_raw(self):
        self.check_subset(dtype="uint16",scale=.02)

    def test_multiband_aster_and_float_dem_radar(self):
        self.check_subset(dtype="float32",count=3)
        self.check_subset(dtype="int16")

    def test_differing_per_band_masks_are_rejected(self):
        source=self.root/"source.tif"; geometry=fixture(source,count=2,differing_masks=True)
        with self.assertRaises(PreparationError) as error:
            raster_subset.prepare_resource({"href":str(source),"geometry":geometry},self.root/"out.tif",limits())
        self.assertEqual(error.exception.code,"unsupported_mask")
        self.assertFalse((self.root/"out.tif").exists())

    def test_wide_geographic_rectangle_inverse_centres_and_full_grid_coverage(self):
        source,destination=self.root/'wide.tif',self.root/'subset.tif'
        geometry={'type':'Polygon','coordinates':[[[126,43],[138,43],[138,48],[126,48],[126,43]]]}
        transform=from_origin(200000,5500000,1000,1000)
        with rasterio.open(source,'w',driver='GTiff',width=700,height=600,count=1,dtype='uint16',
                           crs='EPSG:32653',transform=transform,nodata=0) as dataset:
            dataset.write(np.ones((1,600,700),dtype='uint16'))
        result=raster_subset.prepare_resource({'href':str(source),'geometry':geometry},destination,
            limits(max_memory_bytes=16_000_000,deadline=time.monotonic()+60))
        self.assertEqual(result['status'],'ready')
        cols,rows=np.meshgrid(np.arange(700)+.5,np.arange(600)+.5)
        lon,lat=Transformer.from_crs('EPSG:32653','EPSG:4326',always_xy=True).transform(
            transform.c+cols*transform.a,transform.f+rows*transform.e)
        expected=(lon>=126)&(lon<=138)&(lat>=43)&(lat<=48)
        actual=np.zeros((600,700),dtype=bool)
        x,y,w,h=result['metadata']['window']
        with rasterio.open(destination) as out:
            actual[y:y+h,x:x+w]=out.dataset_mask()>0
            np.testing.assert_array_equal(out.read(),np.ones((1,h,w),dtype='uint16'))
            self.assertEqual(out.transform,window_transform(Window(x,y,w,h),transform))
        # Check the whole original grid, so a too-small envelope cannot hide
        # missed interior pixels outside the output rectangle.
        np.testing.assert_array_equal(actual,expected)

    def test_pixel_centres_on_geographic_polygon_boundary_are_included(self):
        source,destination=self.root/'boundary.tif',self.root/'subset.tif'
        transform=from_origin(-1,5,1,1)
        geometry={'type':'Polygon','coordinates':[[[.5,.5],[3.5,.5],[.5,3.5],[.5,.5]]]}
        with rasterio.open(source,'w',driver='GTiff',width=7,height=7,count=1,dtype='uint8',
                           crs='EPSG:4326',transform=transform,nodata=0) as dataset:
            dataset.write(np.ones((1,7,7),dtype='uint8'))
        result=raster_subset.prepare_resource({'href':str(source),'geometry':geometry},destination,limits())
        cols,rows=np.meshgrid(np.arange(7)+.5,np.arange(7)+.5)
        lon=transform.c+cols;lat=transform.f-rows
        expected=(lon>=.5)&(lat>=.5)&(lon+lat<=4)
        actual=np.zeros((7,7),dtype=bool)
        x,y,w,h=result['metadata']['window']
        with rasterio.open(destination) as out:actual[y:y+h,x:x+w]=out.dataset_mask()>0
        np.testing.assert_array_equal(actual,expected)
        self.assertTrue(actual[1,1]);self.assertTrue(actual[4,4]);self.assertTrue(actual[4,1])

    def test_empty_and_pixel_and_download_limits(self):
        source=self.root/"source.tif";geometry=fixture(source)
        with self.assertRaises(PreparationError):
            raster_subset.prepare_resource({"href":str(source),"geometry":geometry},self.root/"out.tif",limits(max_pixels=1))
        empty={"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,1],[0,0]]]}
        self.assertEqual(raster_subset.prepare_resource({"href":str(source),"geometry":empty},self.root/"out.tif",limits())["status"],"empty")
        with self.assertRaises(PreparationError):
            download_source({"href":str(source)},self.root/"copy.tif",limits(max_source_bytes=8))
        self.assertFalse((self.root/"copy.tif").exists())

    def test_short_original_response_is_not_a_ready_file(self):
        response=io.BytesIO(b"short")
        response.status=200;response.headers={"Content-Length":"100"}
        with patch("preparation_io.urlopen",return_value=response),self.assertRaises(PreparationError) as error:
            download_source({"href":"https://example.test/data.tif"},self.root/"copy.tif",limits())
        self.assertEqual(error.exception.code,"incomplete_source")
        self.assertFalse((self.root/"copy.tif").exists())

    def test_external_lst_interpretation_is_separate_from_embedded_scaling(self):
        source=self.root/"source.tif";geometry=fixture(source,scale=1)
        interpretation={"scale":.02,"units":"K","offset":0}
        result=raster_subset.prepare_resource({"href":str(source),"geometry":geometry,"profile_interpretation":interpretation},self.root/"out.tif",limits())
        self.assertEqual(result["metadata"]["source_grid"]["scale"],[1.0])
        self.assertEqual(result["metadata"]["profile_interpretation"],interpretation)
        with rasterio.open(self.root/"out.tif") as out:self.assertEqual(out.scales,(1.0,))

    def test_strict_http_ranges_and_remote_raster_opener(self):
        source=self.root/"source.tif";geometry=fixture(source)
        blob=source.read_bytes()
        class Origin(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_HEAD(self):
                self.send_response(200);self.send_header("Content-Length",str(len(blob)));self.end_headers()
            def do_GET(self):
                start,end=map(int,self.headers['Range'].removeprefix('bytes=').split('-'))
                body=blob[start:end+1]
                self.send_response(200 if self.path=='/ignore' else 206)
                self.send_header('Content-Range',f'bytes {start}-{end}/{len(blob)}')
                self.send_header('Content-Length',str(len(body)))
                self.end_headers();self.wfile.write(body[:-3] if self.path=='/short' else body)
                self.close_connection=True
        server=ThreadingHTTPServer(('127.0.0.1',0),Origin)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base=f'http://127.0.0.1:{server.server_port}'
        try:
            result=raster_subset.prepare_resource({'href':base+'/valid','geometry':geometry},self.root/'remote.tif',limits())
            self.assertEqual(result['status'],'ready');self.assertEqual(result['metadata']['source_download'],'bounded_http_ranges')
            with rasterio.open(source) as src,rasterio.open(self.root/'remote.tif') as out:
                x,y,w,h=result['metadata']['window'];np.testing.assert_array_equal(out.read(),src.read(window=Window(x,y,w,h)))
            for path,code in (('/ignore','invalid_range'),('/short','incomplete_range')):
                reader=RangeSource(base+path,limits())
                with self.assertRaises(PreparationError) as error:reader.block(0)
                self.assertEqual(error.exception.code,code)
            with self.assertRaises(PreparationError) as error:RangeSource(base+'/valid',limits(max_source_bytes=1)).block(0)
            self.assertEqual(error.exception.code,'transfer_limit')
        finally:
            server.shutdown();server.server_close();thread.join()


@unittest.skipUnless(os.getenv("SPUTNIK_TEST_DATABASE")=="1","An isolated database is required")
class PackageDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        storage.initialize()

    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.root=Path(self.temporary.name)
        self.directory_patch=patch.object(cfg,"PREPARATION_DIR",str(self.root/"jobs"));self.directory_patch.start()
        with storage.database() as db:
            db.execute("TRUNCATE preparation_jobs,sessions")
        self.session,self.cookie=storage.get_session({},create=True)
        self.source=self.root/"source.tif";self.geometry=fixture(self.source)
        self.selection={"id":"sel1","run_id":"run1","plan_id":"plan1","plan_name":"First season","item_id":"scene",
            "product":"sentinel-2","profile_id":"surface","profile_version":"1","area":{"geometry":self.geometry},
            "query":{"product":"sentinel-2","provider":"mpc","collection":"sentinel-2-l2a","geometry":self.geometry},
            "files":[{"asset":"B04","media":"image/tiff","size":self.source.stat().st_size,"size_basis":"stac"}]}
        self.state={"revision":0,"goal":"surface","selections":[self.selection]}

    def tearDown(self):
        self.directory_patch.stop();self.temporary.cleanup()

    def prepare(self,state=None,mode="crop"):
        with patch("package_service.accepted_profiles",return_value={"sentinel-2":"cog"}),storage.database() as db:
            return package_service.prepare(self.session,state or self.state,{"mode":mode},{"db":db})["package_id"]

    def test_dedup_sources_and_separate_crops(self):
        other=json.loads(json.dumps(self.selection));other.update(id="sel2",run_id="run2")
        other["area"]["geometry"]["coordinates"][0][0][0]+=.001
        state={**self.state,"selections":[self.selection,other]}
        with patch("package_service.accepted_profiles",return_value={"sentinel-2":"cog"}):
            self.assertEqual(len(package_service.build_manifest(self.session,state,{"mode":"original"})["resources"]),1)
            self.assertEqual(len(package_service.build_manifest(self.session,state,{"mode":"crop"})["resources"]),2)
            estimate=package_service.estimate(self.session,state,{"mode":"crop"},{})
            self.assertEqual(estimate["known_source_bytes"],self.source.stat().st_size)
            self.assertEqual(estimate["unknown_source_count"],0)
            self.assertEqual(len(estimate["resources"]),2)
            for selection in state["selections"]:selection["files"][0]["size"]=None
            self.assertEqual(package_service.estimate(self.session,state,{"mode":"crop"},{})["unknown_source_count"],1)

    def test_queue_real_file_zip_download_and_owner(self):
        identifier=self.prepare();job=preparation_worker.claim()
        self.assertEqual(job["id"],identifier)
        resolver=lambda resource:{**resource,"href":str(self.source)}
        self.assertEqual(preparation_worker.process_job(job,resolver=resolver),"ready")
        status=package_service.status(self.session,{"id":identifier})
        self.assertEqual(status["status"],"ready");self.assertIn("download_url",status)
        path,_=package_service.download(self.session,{"id":identifier})
        import app
        environ={};setup_testing_defaults(environ)
        environ.update(PATH_INFO='/api/guided/package/download',QUERY_STRING='id='+identifier,HTTP_COOKIE=self.cookie,REQUEST_METHOD='GET')
        headers={}
        def start(status,values,exc_info=None):headers.update(status=status,values=dict(values))
        transferred=b''.join(app.application(environ,start))
        self.assertTrue(headers['status'].startswith('200 '));self.assertEqual(transferred,path.read_bytes())
        self.assertEqual(headers['values']['Content-Type'],'application/zip')
        with zipfile.ZipFile(path) as archive:
            passport=json.loads(archive.read("manifest.json"));self.assertEqual(passport["selections"][0]["run_id"],"run1")
            file=next(n for n in archive.namelist() if n.startswith("data/"));out=self.root/"received.tif";out.write_bytes(archive.read(file))
        with rasterio.open(out) as ds:self.assertEqual(ds.crs.to_epsg(),32653)
        stranger={**self.session,"id":"other-session"}
        with self.assertRaises(Exception) as error:package_service.download(stranger,{"id":identifier})
        self.assertEqual(error.exception.status,404)

    def test_partial_retry_keeps_prepared_parts(self):
        state=json.loads(json.dumps(self.state));state["selections"][0]["files"].append({"asset":"B03","media":"image/tiff"})
        identifier=self.prepare(state);job=preparation_worker.claim()
        def resolver(resource):
            if resource["asset"]=="B03":raise PreparationError("source_error","Fixture partial failure",True)
            return {**resource,"href":str(self.source)}
        self.assertEqual(preparation_worker.process_job(job,resolver=resolver),"partial")
        before=package_service.status(self.session,{"id":identifier})
        ready_key=next(k for k,v in before["parts"].items() if v["status"]=="ready")
        with storage.database() as db:package_service.retry(self.session,{"id":identifier},{"db":db})
        calls=[]
        def recovered(resource):calls.append(resource["asset"]);return {**resource,"href":str(self.source)}
        self.assertEqual(preparation_worker.process_job(preparation_worker.claim(),resolver=recovered),"ready")
        self.assertEqual(calls,["B03"])
        self.assertEqual(package_service.status(self.session,{"id":identifier})["parts"][ready_key]["attempts"],1)

    def test_old_spatial_recipe_does_not_reuse_even_ready_parts(self):
        identifier=self.prepare();resolver=lambda resource:{**resource,'href':str(self.source)}
        self.assertEqual(preparation_worker.process_job(preparation_worker.claim(),resolver=resolver),'ready')
        with storage.database() as db:
            manifest=db.execute('SELECT manifest FROM preparation_jobs WHERE id=%s',(identifier,)).fetchone()['manifest']
            for resource in manifest['resources']:resource.pop('handler_version')
            db.execute("UPDATE preparation_jobs SET manifest=%s,status='queued' WHERE id=%s",(Jsonb(manifest),identifier))
        calls=[]
        def must_not_resolve(resource):calls.append(resource);raise AssertionError('Old recipe must not be executed')
        self.assertEqual(preparation_worker.process_job(preparation_worker.claim(),resolver=must_not_resolve),'error')
        value=package_service.status(self.session,{'id':identifier})
        self.assertFalse(calls);self.assertNotIn('download_url',value)
        self.assertEqual(next(iter(value['parts'].values()))['error']['code'],'obsolete_recipe')

    def test_ready_cog1_is_projected_as_obsolete_without_changing_history(self):
        identifier=self.prepare();resolver=lambda resource:{**resource,'href':str(self.source)}
        self.assertEqual(preparation_worker.process_job(preparation_worker.claim(),resolver=resolver),'ready')
        archive,_=package_service.download(self.session,{'id':identifier});original_bytes=archive.read_bytes()
        with storage.database() as db:
            manifest=db.execute('SELECT manifest FROM preparation_jobs WHERE id=%s',(identifier,)).fetchone()['manifest']
            for resource in manifest['resources']:resource['handler_version']='1'
            db.execute('UPDATE preparation_jobs SET manifest=%s WHERE id=%s',(Jsonb(manifest),identifier))
        value=package_service.status(self.session,{'id':identifier})
        self.assertEqual(value['status'],'error');self.assertEqual(value['error_code'],'obsolete_recipe')
        self.assertNotIn('download_url',value)
        with self.assertRaises(Exception) as error:package_service.download(self.session,{'id':identifier})
        self.assertEqual(error.exception.status,409);self.assertEqual(error.exception.code,'obsolete_recipe')
        self.assertEqual(archive.read_bytes(),original_bytes)
        with storage.database() as db:
            row=db.execute('SELECT status,manifest FROM preparation_jobs WHERE id=%s',(identifier,)).fetchone()
            self.assertEqual(row['status'],'ready');self.assertEqual(row['manifest'],manifest)

    def test_original1_still_downloads_identical_source_bytes(self):
        identifier=self.prepare(mode='original');resolver=lambda resource:{**resource,'href':str(self.source)}
        self.assertEqual(preparation_worker.process_job(preparation_worker.claim(),resolver=resolver),'ready')
        path,_=package_service.download(self.session,{'id':identifier})
        with zipfile.ZipFile(path) as archive:
            manifest=json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['resources'][0]['handler_version'],'1')
            file=next(name for name in archive.namelist() if name.startswith('data/'))
            self.assertEqual(archive.read(file),self.source.read_bytes())

    def test_legacy_netcdf1_remains_preparable_and_downloadable(self):
        from test_netcdf_subset import fixture as netcdf_fixture
        source=self.root/'source.nc';netcdf_fixture(source)
        geometry={'type':'Polygon','coordinates':[[[1,1],[4,1],[4,4],[1,1]]]}
        selection={**self.selection,'product':'sentinel-5p-so2','profile_id':'so2',
            'query':{'product':'sentinel-5p-so2','provider':'mpc','collection':'sentinel-5p-l2-netcdf','geometry':geometry},
            'area':{'geometry':geometry},'files':[{'asset':'so2','media':'application/x-netcdf','size':source.stat().st_size}]}
        with storage.database() as db:
            identifier=package_service.prepare(self.session,{**self.state,'selections':[selection]},{'mode':'crop'},{'db':db})['package_id']
            manifest=db.execute('SELECT manifest FROM preparation_jobs WHERE id=%s',(identifier,)).fetchone()['manifest']
            for resource in manifest['resources']:resource.pop('handler_version')
            db.execute('UPDATE preparation_jobs SET manifest=%s WHERE id=%s',(Jsonb(manifest),identifier))
        resolver=lambda resource:{**resource,'href':str(source)}
        self.assertEqual(preparation_worker.process_job(preparation_worker.claim(),resolver=resolver),'ready')
        value=package_service.status(self.session,{'id':identifier});self.assertEqual(value['status'],'ready')
        path,_=package_service.download(self.session,{'id':identifier})
        with zipfile.ZipFile(path) as archive:
            self.assertTrue(any(name.endswith('.nc') for name in archive.namelist()))

    def test_expiration_and_unknown_size_are_honest(self):
        self.selection["files"][0]["size"]=None
        value=package_service.estimate(self.session,self.state,{"mode":"original"},{})
        self.assertEqual(value["unknown_source_count"],1);self.assertIsNone(value["estimated_output_bytes"])
        identifier=self.prepare(mode="original")
        with storage.database() as db:db.execute("UPDATE preparation_jobs SET expires=now()-interval '1 second' WHERE id=%s",(identifier,))
        with self.assertRaises(Exception) as error:package_service.status(self.session,{"id":identifier})
        self.assertEqual(error.exception.status,410)
        preparation_worker.cleanup()
        with storage.database() as db:self.assertEqual(db.execute("SELECT status FROM preparation_jobs WHERE id=%s",(identifier,)).fetchone()["status"],"expired")

    def test_size_checks_are_bounded_and_continue_on_next_estimate(self):
        selections=[]
        for i in range(3):
            selected=json.loads(json.dumps(self.selection));selected.update(id='s'+str(i),item_id='scene'+str(i))
            selected['files'][0]['size']=None;selections.append(selected)
        state={**self.state,'selections':selections};calls=[]
        def item(params):
            calls.append(params['id']);return {'assets':{'B04':{},'unselected':{}}},'source'
        def sizes(value):
            self.assertEqual(list(value['assets']),['B04']);return {'B04':None}
        services={'item':item,'sizes':sizes}
        first=package_service.estimate(self.session,state,{'mode':'original'},services)
        self.assertEqual(calls,['scene0','scene1']);self.assertEqual(first['unknown_source_count'],3)
        package_service.estimate(self.session,{**state,'estimate':first},{'mode':'original'},services)
        self.assertEqual(calls,['scene0','scene1','scene2'])
