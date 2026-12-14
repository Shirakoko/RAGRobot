"""Content-addressed original images stored beside a knowledge collection."""

import hashlib
import os
import re
from pathlib import Path

from utils.feishu_images import MAX_IMAGE_BYTES, image_mime_type

IMAGE_ASSET = "asset_sha256"
_SHA256 = re.compile(r"[a-f0-9]{64}")


class ImageAssets:
    def __init__(self, directory: Path):
        self.directory = directory

    def path(self, key: object) -> Path:
        if not isinstance(key, str) or not _SHA256.fullmatch(key):
            raise ValueError("原图标识无效")
        return self.directory / key

    def contains(self, key: object) -> bool:
        try:
            path = self.path(key)
            return not self.directory.is_symlink() and not path.is_symlink() and path.is_file()
        except (OSError, ValueError):
            return False

    def read(self, key: object) -> tuple[str, bytes]:
        path = self.path(key)
        if not self.contains(key):
            raise FileNotFoundError("快照中没有可读的原图文件")
        with path.open("rb") as stream:
            data = stream.read(MAX_IMAGE_BYTES + 1)
        mime = image_mime_type(data)
        if len(data) > MAX_IMAGE_BYTES or mime is None or hashlib.sha256(data).hexdigest() != key:
            raise ValueError("快照原图格式、大小或校验和无效")
        return mime, data

    def put(self, image: tuple[str, bytes]) -> str:
        mime, data = image
        detected = image_mime_type(data)
        if len(data) > MAX_IMAGE_BYTES or detected is None or detected != mime:
            raise ValueError("不能保存不受支持的文档图片")
        key = hashlib.sha256(data).hexdigest()
        path = self.path(key)
        if not path.exists():
            with path.open("xb") as out:
                out.write(data)
                out.flush()
                # Flush original bytes before the future pointer swap.
                os.fsync(out.fileno())
        return key
