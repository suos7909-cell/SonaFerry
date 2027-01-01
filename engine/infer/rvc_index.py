"""Limited reader for L2 features in standard RVC exports.

Never pass an arbitrary file to faiss.read_index. Parse only dense float layouts
and build in-memory Flat / IVFFlat objects. Feature rows and IDs are created
together, independent of any row IDs supplied by the file.
"""
from __future__ import annotations

from pathlib import Path
import struct

import numpy as np

from infer.retrieval import retrieval_weights

MAX_INDEX = 512 * 1024**2
_INVALID = '不支持或已损坏的检索文件，请用 RVC 导出的 added_*.index（Flat 或 IVF Flat，L2）'


class _Reader:
    def __init__(self, stream, size):
        self.stream = stream
        self.remaining = size

    def take(self, size):
        if not 0 <= size <= self.remaining:
            raise ValueError(_INVALID)
        data = self.stream.read(size)
        if len(data) != size:
            raise ValueError(_INVALID)
        self.remaining -= size
        return data

    def unpack(self, fmt):
        fmt = '<' + fmt
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))

    def header(self, dimension, *, centers=False):
        tag, d, count, _, _, trained, metric = self.unpack('4siqqqBi')
        if tag not in (b'IxF2', b'IwFl') or trained != 1 or metric != 1:
            raise ValueError(_INVALID)
        if d not in (256,768) or (dimension and dimension != d):
            raise ValueError('索引维度与 RVC 模型不符。v1 需要 256 维，v2 需要 768 维。')
        if not centers and count < 8:
            raise ValueError('索引没有足够的音色特征。请选择已添加特征的 added_*.index。')
        if count < 1 or count*d*4 > self.remaining:
            raise ValueError(_INVALID)
        return tag, d, count

    def vectors(self, count, d):
        data = np.frombuffer(self.take(4*count*d), dtype='<f4').reshape(count,d)
        for start in range(0,count,2048):
            rows = data[start:start+2048]
            if not np.isfinite(rows).all() or np.abs(rows).max() > 1e4:
                raise ValueError('索引特征包含无效数值，请更换索引。')
        return data

    def flat(self, count, d):
        if self.unpack('Q') != (count*d,):
            raise ValueError(_INVALID)
        return self.vectors(count,d)

    def buckets(self, nlist, d, count):
        if self.unpack('BQ') != (0,0) or self.unpack('4sQQ') != (b'ilar',nlist,4*d):
            raise ValueError(_INVALID)
        mode, entries = self.unpack('4sQ')
        if mode == b'full' and entries == nlist:
            sizes = list(self.unpack(f'{nlist}Q'))
        elif mode == b'sprs' and 0 < entries <= 2*nlist and entries % 2 == 0:
            sizes = [0]*nlist
            for _ in range(entries//2):
                key, size = self.unpack('QQ')
                if key >= nlist or sizes[key] or not size:
                    raise ValueError(_INVALID)
                sizes[key] = size
        else:
            raise ValueError(_INVALID)
        if sum(sizes) != count or self.remaining != count*(4*d+8):
            raise ValueError(_INVALID)
        return sizes


def load_feature_index(path, dimension=None):
    import faiss

    path = Path(path)
    if not path.is_file() or not 0 < path.stat().st_size <= MAX_INDEX:
        raise ValueError('检索文件为空、不可用或超过 512 MB。')
    with path.open('rb') as stream:
        source = _Reader(stream, path.stat().st_size)
        tag, d, count = source.header(dimension)
        if tag == b'IxF2':
            features = source.flat(count, d)
            if source.remaining or stream.read(1):
                raise ValueError(_INVALID)
            result = faiss.IndexFlatL2(d)
            result.add(features)
            return result, features

        nlist, nprobe = source.unpack('QQ')
        if not 1 <= nlist <= min(65536, count) or not 1 <= nprobe <= nlist:
            raise ValueError(_INVALID)
        if source.header(d, centers=True) != (b'IxF2',d,nlist):
            raise ValueError(_INVALID)
        centers = source.flat(nlist,d)
        sizes = source.buckets(nlist,d,count)
        quantizer = faiss.IndexFlatL2(d)
        quantizer.add(centers)
        result = faiss.IndexIVFFlat(quantizer,d,nlist,faiss.METRIC_L2)
        result.is_trained = True
        result.nprobe = min(nprobe,64)
        features = np.empty((count,d), dtype=np.float32)
        cursor = 0
        for bucket, size in enumerate(sizes):
            if not size:
                continue
            dest = features[cursor:cursor+size]
            dest[:] = source.vectors(size,d)
            source.take(size*8)
            ids = np.arange(cursor,cursor+size,dtype=np.int64)
            codes = dest.view(np.uint8)
            result.invlists.add_entries(bucket,size,faiss.swig_ptr(ids),faiss.swig_ptr(codes))
            cursor += size
        if cursor != count or source.remaining or stream.read(1):
            raise ValueError(_INVALID)
        result.ntotal = cursor
        return result, features


def retrieve(index, features, query):
    """Some IVF lists can have fewer than eight neighbors for a given frame."""
    distances, ids = index.search(np.ascontiguousarray(query, dtype=np.float32), k=8)
    valid = (ids >= 0) & (ids < len(features))
    good = valid.any(axis=1)
    out = query.copy()
    if good.any():
        safe = np.where(valid[good], ids[good], 0)
        weights = retrieval_weights(np.where(valid[good], np.maximum(distances[good], 0), 1e30))
        weights[~valid[good]] = 0.
        weights /= weights.sum(axis=1,keepdims=True)
        out[good] = np.einsum('ijk,ij->ik', features[safe], weights)
    return out
