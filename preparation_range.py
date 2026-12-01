"""Strict HTTP random access for Rasterio's GDAL opener protocol.

Every actual 206 body is counted, including repeated reads after cache eviction.
An origin ignoring Range is rejected before any full body is read.
"""

from collections import OrderedDict
import io
import re
import time
import uuid
from urllib.request import Request, urlopen

from preparation_errors import PreparationError
from preparation_io import check_limits


class RangeSource:
    block_size = 64 * 1024

    def __init__(self, href, limits, filename=None):
        self.href, self.limits, self.filename = href, limits, filename or "source-"+uuid.uuid4().hex+".tif"
        self.cache = OrderedDict()
        self.cache_limit = max(self.block_size, min(8 * 1024**2, limits["max_memory_bytes"] // 8))
        self.cache_bytes = self.transferred = self.requests = 0
        self.error = None
        try:
            check_limits(limits)
            with urlopen(Request(href, method="HEAD", headers={"Accept-Encoding":"identity"}), timeout=self.timeout()) as response:
                length = response.headers.get("Content-Length", "")
                if not length.isdecimal() or int(length) <= 0:
                    raise PreparationError("range_metadata", "Поставщик не сообщает размер для безопасного оконного чтения.", True)
                self.size = int(length)
                self.etag = response.headers.get("ETag")
        except PreparationError:
            raise
        except (OSError, ValueError):
            raise PreparationError("source_error", "Не удалось проверить источник оконного чтения.", True) from None

    def timeout(self):
        return max(.1, min(20, self.limits["deadline"]-time.monotonic()))

    def opener(self, path, mode="rb"):
        if str(path) != self.filename or mode not in ("r", "rb"):
            raise FileNotFoundError(str(path))
        return RangeReader(self)

    def block(self, offset):
        try:
            check_limits(self.limits)
            if offset in self.cache:
                self.cache.move_to_end(offset)
                return self.cache[offset]
            end = min(self.size-1, offset+self.block_size-1)
            expected = end-offset+1
            if self.transferred+expected > self.limits["max_source_bytes"]:
                raise PreparationError("transfer_limit", "Превышен лимит фактически переданных байтов оконного чтения.")
            headers={"Range":f"bytes={offset}-{end}","Accept-Encoding":"identity"}
            if self.etag:
                headers["If-Match"] = self.etag
            with urlopen(Request(self.href, headers=headers), timeout=self.timeout()) as response:
                match=re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",response.headers.get("Content-Range", ""))
                if response.status != 206 or not match or tuple(map(int,match.groups())) != (offset,end,self.size):
                    raise PreparationError("invalid_range", "Поставщик не подтвердил точный диапазон исходного файла.", True)
                length=response.headers.get("Content-Length", "")
                if length and (not length.isdecimal() or int(length) != expected):
                    raise PreparationError("invalid_range", "Размер диапазона не соответствует ответу поставщика.", True)
                chunks=[];received=0
                read=getattr(response,"read1",response.read)
                while received < expected:
                    check_limits(self.limits)
                    chunk=read(min(65536,expected-received))
                    if not chunk:
                        break
                    received+=len(chunk);self.transferred+=len(chunk)
                    chunks.append(chunk)
                self.requests+=1
                if received != expected:
                    raise PreparationError("incomplete_range", "Поставщик передал неполный диапазон исходного файла.", True)
                data=b"".join(chunks)
            while self.cache and self.cache_bytes+len(data)>self.cache_limit:
                _,removed=self.cache.popitem(last=False);self.cache_bytes-=len(removed)
            self.cache[offset]=data;self.cache_bytes+=len(data)
            return data
        except PreparationError as error:
            self.error=error
            raise
        except (OSError, ValueError):
            self.error=PreparationError("source_error", "Не удалось прочитать диапазон исходного файла.", True)
            raise self.error from None


class RangeReader(io.RawIOBase):
    def __init__(self, source):
        super().__init__();self.source=source;self.position=0
    def readable(self):return True
    def seekable(self):return True
    def tell(self):return self.position
    def seek(self, offset, whence=0):
        if whence not in (0,1,2):raise ValueError("Invalid seek origin")
        position=offset if whence==0 else self.position+offset if whence==1 else self.source.size+offset
        if position<0:raise ValueError("Negative seek")
        self.position=position;return position
    def read(self,size=-1):
        if self.closed:raise ValueError("Closed source")
        size=self.source.size-self.position if size is None or size<0 else min(size,self.source.size-self.position)
        if size<=0:return b""
        if size>self.source.limits["max_memory_bytes"]//4:
            error=PreparationError("memory_limit", "Запрошенный блок чтения превышает лимит памяти.")
            self.source.error=error;raise error
        output=[];remaining=size
        while remaining:
            offset=(self.position//self.source.block_size)*self.source.block_size
            block=self.source.block(offset);start=self.position-offset;count=min(remaining,len(block)-start)
            if count<=0:break
            output.append(block[start:start+count]);self.position+=count;remaining-=count
        return b"".join(output)
    def readinto(self,buffer):
        data=self.read(len(buffer));buffer[:len(data)]=data;return len(data)
