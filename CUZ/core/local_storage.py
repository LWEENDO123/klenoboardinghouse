import io
import mimetypes
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace


class LocalStorageClient:
    """Small filesystem-backed replacement for the Railway S3 client."""

    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, root: str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, bucket: str, key: str) -> Path:
        relative = Path(key.replace("/", os.sep))
        path = (self.root / bucket / relative).resolve()
        if self.root not in path.parents:
            raise ValueError("Storage key escapes the local storage directory")
        return path

    def put_object(self, Bucket: str, Key: str, Body, ContentType=None, **kwargs):
        path = self._path(Bucket, Key)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = Body.read() if hasattr(Body, "read") else Body
        path.write_bytes(data)
        return {"ETag": "local"}

    def head_object(self, Bucket: str, Key: str):
        path = self._path(Bucket, Key)
        if not path.is_file():
            raise self.exceptions.NoSuchKey(Key)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return {
            "ContentLength": path.stat().st_size,
            "ContentType": content_type,
            "LastModified": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc),
        }

    def get_object(self, Bucket: str, Key: str, Range=None):
        path = self._path(Bucket, Key)
        if not path.is_file():
            raise self.exceptions.NoSuchKey(Key)
        data = path.read_bytes()
        if Range:
            start, end = Range.removeprefix("bytes=").split("-")
            data = data[int(start): int(end) + 1]
        return {"Body": io.BytesIO(data), **self.head_object(Bucket, Key)}

    def list_objects_v2(self, Bucket: str, Prefix="", **kwargs):
        root = self._path(Bucket, Prefix)
        search_root = root if root.is_dir() else root.parent
        contents = []
        if search_root.exists():
            for path in search_root.rglob("*"):
                if path.is_file():
                    key = path.relative_to(self._path(Bucket, "")).as_posix()
                    if key.startswith(Prefix):
                        contents.append({"Key": key, "Size": path.stat().st_size})
        return {"Contents": contents}

    def upload_file(self, Filename: str, Bucket: str, Key: str, **kwargs):
        with open(Filename, "rb") as source:
            return self.put_object(Bucket=Bucket, Key=Key, Body=source)

    def download_file(self, Bucket: str, Key: str, Filename: str):
        source = self._path(Bucket, Key)
        if not source.is_file():
            raise self.exceptions.NoSuchKey(Key)
        Path(Filename).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, Filename)

    def generate_presigned_url(self, ClientMethod, Params, ExpiresIn=3600, **kwargs):
        base_url = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
        return f"{base_url}/media/{Params['Key']}"
