"""Synchronous local-directory implementation of the bk-repo mock."""
import hashlib
import io
import os
import shutil
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def _md5_of(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class RepoService:
    def __init__(self, values: Dict):
        env_root = os.getenv("MOCK_REPO_ROOT")
        self.root = Path(env_root or values["repo"]["root_dir"]).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._md5_cache: Dict[Tuple[str, int, int], str] = {}

    def resolve(self, rel: str) -> Path:
        """Resolve a relative path under root, rejecting traversal."""
        clean = rel.lstrip("/")
        parts = [p for p in clean.split("/") if p and p != "."]
        if any(p == ".." for p in parts):
            raise ValueError("path traversal rejected")
        return (self.root.joinpath(*parts)).resolve()

    def file_md5(self, path: Path) -> str:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if key not in self._md5_cache:
            self._md5_cache[key] = _md5_of(path)
        return self._md5_cache[key]

    def get_file(self, rel: str) -> Optional[Path]:
        p = self.resolve(rel)
        return p if p.is_file() else None

    def put_file(self, rel: str, content: bytes) -> Path:
        return self.put_stream(rel, [content])

    async def put_async_stream(self, rel: str, chunks) -> Path:
        """Chunked write so 100MB+ media uploads do not buffer in memory."""
        p = self.resolve(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        with tmp.open("wb") as f:
            async for chunk in chunks:
                if chunk:
                    f.write(chunk)
        os.replace(tmp, p)
        self._md5_cache.pop((str(p), 0, 0), None)
        return p

    def list_dir(self, project: str, bucket: str, key_prefix: str, page_size: int = 1000,
                 page_number: int = 1) -> Dict:
        base = self.resolve(f"{project}/{bucket}/{key_prefix or ''}")
        records: List[Dict] = []
        if base.is_dir():
            for entry in sorted(base.iterdir()):
                full = "/" + entry.relative_to(self.root).as_posix()
                if entry.is_dir():
                    records.append({"folder": True, "name": entry.name, "fullPath": full,
                                    "size": 0, "md5": ""})
                else:
                    st = entry.stat()
                    records.append({"folder": False, "name": entry.name, "fullPath": full,
                                    "size": st.st_size, "md5": self.file_md5(entry)})
        total_pages = max(1, (len(records) + page_size - 1) // page_size)
        start = (page_number - 1) * page_size
        return {
            "totalPages": total_pages,
            "pageNumber": page_number,
            "pageSize": page_size,
            "count": len(records),
            "records": records[start:start + page_size],
        }

    def move(self, src_full: str, dest_full: str, overwrite: bool = False) -> bool:
        src = self.resolve(src_full)
        dst = self.resolve(dest_full)
        if not src.exists():
            return False
        if dst.exists() and not overwrite:
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        os.rename(src, dst)
        return True

    def batch_zip(self, project: str, bucket: str, paths: List[str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in paths:
                full = self.resolve(f"{project}/{bucket}/{p.lstrip('/')}")
                if full.is_file():
                    zf.write(full, arcname=full.name)
        return buf.getvalue()
