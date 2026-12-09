import hashlib
import json
import os
import stat
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

from .client import http_url
from .config import Config
from .models import MAX_LARGE_ATTACHMENT, PigeonError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def transfer(config: Config, path: str, *, data: bytes | None = None):
    request = Request(
        http_url(config.relay) + path,
        data=data,
        headers={
            "Authorization": f"Bearer {config.token}",
            "Content-Type": "application/octet-stream",
        },
    )
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=15) as response:
            payload = response.read(MAX_LARGE_ATTACHMENT + 1)
            return payload, response.headers
    except HTTPError as exc:
        code = exc.code
        try:
            detail = json.loads(exc.read(4096)).get("detail")
        except (OSError, ValueError, AttributeError):
            detail = None
        finally:
            exc.close()
        # The relay's own explanation is most precise, such as the peer's size limit.
        if code in (409, 413, 429) and isinstance(detail, str) and detail.isprintable():
            raise PigeonError("transfer", detail[:200]) from None
        reason = {
            404: "Open session or attachment not found.",
            409: "Peer attachment support is unavailable.",
            413: "Attachment is too large for this relay or peer.",
            429: "Relay transfer limit reached. Try again later.",
        }.get(code, f"Attachment transfer failed (HTTP {code}).")
        raise PigeonError("transfer", reason) from None
    except (URLError, OSError, TimeoutError) as exc:
        raise PigeonError("transfer", "Could not reach the attachment endpoint.") from exc


def upload_file(config: Config, conversation_id: UUID, source: Path):
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise PigeonError("file_type", "Choose a regular file.")
            data = file.read(MAX_LARGE_ATTACHMENT + 1)
    except OSError as exc:
        raise PigeonError("file_read", "Could not read the selected file.") from exc
    # The relay enforces the peer's limit, 1 MiB or 4 MiB.
    if not 0 < len(data) <= MAX_LARGE_ATTACHMENT:
        raise PigeonError("size", "Attachment must be between 1 byte and 4 MiB.")
    query = urlencode({"filename": source.name})
    body, _ = transfer(config, f"/v1/sessions/{conversation_id}/attachments?{query}", data=data)
    result = json.loads(body)
    if result["sha256"] != hashlib.sha256(data).hexdigest():
        raise PigeonError("integrity", "Relay reported a different attachment digest.")
    result["reference"] = f"pigeon-attachment:{result['id']}"
    result["bytes"] = len(data)
    result["block"] = attachment_block(result)
    return result


def attachment_block(record: dict) -> str:
    """One line a message can carry so the peer can fetch and verify the file."""
    return (
        f"[pigeon-attachment id={record['id']} name={json.dumps(record['filename'])} "
        f"bytes={record['bytes']} sha256={record['sha256']}]"
    )


def download_file(
    config: Config,
    conversation_id: UUID,
    attachment_id: UUID,
    target: Path,
    expected_sha256: str | None = None,
):
    data, headers = fetch(config, conversation_id, attachment_id, expected_sha256)
    return save_new(target, data, 0o600)


def fetch(config: Config, conversation_id: UUID, attachment_id: UUID, expected_sha256):
    data, headers = transfer(config, f"/v1/sessions/{conversation_id}/attachments/{attachment_id}")
    digest = hashlib.sha256(data).hexdigest()
    if (
        not 0 < len(data) <= MAX_LARGE_ATTACHMENT
        or digest != headers.get("X-Pigeon-SHA256")
        or (expected_sha256 is not None and digest != expected_sha256)
    ):
        raise PigeonError("integrity", "Attachment failed integrity verification.")
    return data, headers


def save_new(target: Path, data: bytes, mode: int) -> dict:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        with os.fdopen(os.open(target, flags, mode), "wb") as file:
            try:
                file.write(data)
                file.flush()
            except OSError:
                target.unlink(missing_ok=True)
                raise
    except FileExistsError:
        raise PigeonError("file_exists", "Choose a destination that does not exist.") from None
    except OSError as exc:
        raise PigeonError("file_write", "Could not save the attachment.") from exc
    return {
        "path": str(target),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def quarantine_root() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "pigeon" / "downloads"


def safe_filename(name: str | None) -> str:
    name = unquote(name or "")
    if (
        not 0 < len(name) <= 120
        or name in {".", ".."}
        or any(char in "/\\" or not char.isprintable() for char in name)
    ):
        return "attachment"
    return name


def download_to_quarantine(
    config: Config, conversation_id: UUID, attachment_id: UUID, expected_sha256: str | None
) -> dict:
    """Save a verified attachment as a read-only file in Pigeon's private downloads folder.

    Agents fetch files here without picking a path, so a peer cannot steer a write
    into the workspace, a dotfile, or a git hook.
    """
    data, headers = fetch(config, conversation_id, attachment_id, expected_sha256)
    folder = quarantine_root() / str(conversation_id) / str(attachment_id)
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for part in (folder, folder.parent, folder.parent.parent):
            part.chmod(0o700)
    except OSError as exc:
        raise PigeonError("file_write", "Could not create the downloads folder.") from exc
    target = folder / safe_filename(headers.get("X-Pigeon-Filename"))
    if target.exists():
        raise PigeonError("file_exists", f"This attachment is already saved at {target}.")
    return save_new(target, data, 0o400)
