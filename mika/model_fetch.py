"""The only network boundary in init. All input comes from the pinned catalog."""

import hashlib
import os
import re
import stat
import tempfile
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from mika.asr_backend import check_asr_model_dir
from mika.init_config import locked_directory, reject_links
from mika.model_catalog import Asset, Model
from mika.storage import mkdir_private

_ORIGINS = {"huggingface.co", "raw.githubusercontent.com"}
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HF_CDN = re.compile(
    r"cdn-lfs\.huggingface\.co"
    r"|cdn-lfs(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?\.hf\.co"
    r"|.+\.(?:cdn|xethub(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?)\.hf\.co"
)


def _hf_cdn_host(netloc: str) -> bool:
    return (
        len(netloc) <= 253
        and all(_DNS_LABEL.fullmatch(label) for label in netloc.split("."))
        and _HF_CDN.fullmatch(netloc) is not None
    )


class _ManualRedirect(HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Do not copy headers, follow arbitrary URLs or drain unbounded redirects.
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _stream(asset: Asset, target):
    opener = build_opener(ProxyHandler({}), _ManualRedirect())
    opener.addheaders = [("User-Agent", "Mika-init")]
    url = asset.url
    origin = urlsplit(url).netloc
    if origin not in _ORIGINS:
        raise ValueError("Rejected download origin or redirect")
    for _ in range(5):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or (
            parsed.netloc != origin
            and not (origin == "huggingface.co" and _hf_cdn_host(parsed.netloc))
        ):
            raise ValueError("Rejected download origin or redirect")
        with opener.open(Request(url), timeout=30) as response:
            if response.status in (301, 302, 303, 307, 308):
                url = urljoin(url, response.headers.get("Location", ""))
                continue
            length = response.headers.get("Content-Length")
            if response.status != 200 or (length is not None and int(length) != asset.size):
                raise ValueError("Unexpected response status or length")
            remaining = asset.size
            digest = hashlib.sha256()
            while chunk := response.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("File too large")
                target.write(chunk)
                digest.update(chunk)
            if remaining or digest.hexdigest() != asset.sha256:
                raise ValueError("Short response or SHA-256 mismatch")
            return
    raise ValueError("Too many redirects")


def _download(asset: Asset, path: Path):
    mkdir_private(path.parent)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
        os.fchmod(f.fileno(), 0o600)
        for attempt in range(3):
            try:
                _stream(asset, f)
                f.flush()
                os.fsync(f.fileno())
                return
            except HTTPError as exc:
                exc.close()
                if attempt < 2 and (exc.code == 429 or 500 <= exc.code < 600):
                    f.seek(0)
                    f.truncate(0)
                    time.sleep(2**attempt)
                    continue
            except (OSError, HTTPException, ValueError):
                pass
            # Never include exception text or a signed URL in output.
            raise ValueError(f"{asset.name}: download or size/SHA-256 verification failed")


def validate(model: Model):
    if not model.files:
        raise ValueError("No files pinned")
    for asset in model.files:
        if (
            not re.fullmatch("[a-f0-9]{64}", asset.sha256)
            or asset.size <= 0
            or Path(asset.name).is_absolute()
            or ".." in Path(asset.name).parts
            or not asset.name
            or Path(asset.name).as_posix() != asset.name
        ):
            raise ValueError(f"{model.id}: invalid or incomplete catalog entry")


def _verify(model: Model, directory: Path, *, rehash: bool):
    expected = {f.name for f in model.files}
    expected.update(str(p) for f in model.files for p in Path(f.name).parents if str(p) != ".")
    for path in (directory, *directory.rglob("*")):
        info = path.lstat()
        is_dir = stat.S_ISDIR(info.st_mode)
        if (
            info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if is_dir else 0o600)
            or not (is_dir or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))
            or (path != directory and str(path.relative_to(directory)) not in expected)
        ):
            raise ValueError(f"Unexpected or unsafe model entry: {path}")
    for file in model.files:
        path = directory / file.name
        if not path.is_file() or path.stat().st_size != file.size:
            raise ValueError(f"Missing or incomplete model file: {file.name}")
        if rehash:
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != file.sha256:
                    raise ValueError(f"SHA-256 mismatch: {file.name}")
    if model.id == "asr":
        check_asr_model_dir(directory)


def cached(model: Model, data: Path) -> bool:
    validate(model)
    directory = model.directory(data)
    reject_links(directory)
    if not directory.exists():
        return False
    _verify(model, directory, rehash=True)
    return True


def install(model: Model, data: Path, *, approved: str):
    if model.consent != approved:
        raise ValueError("Missing model approval")
    validate(model)
    directory = model.directory(data)
    with locked_directory(directory.parent):
        if cached(model, data):
            return
        with tempfile.TemporaryDirectory(dir=directory.parent) as name:
            stage = Path(name)
            stage.chmod(0o700)
            for asset in model.files:
                _download(asset, stage / asset.name)
            _verify(model, stage, rehash=False)
            reject_links(directory)
            if directory.exists():
                raise ValueError("Concurrent model installation")
            stage.rename(directory)
