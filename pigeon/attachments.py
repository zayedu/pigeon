import fnmatch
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


# Folders and file patterns an agent must never send, whatever a message says. A
# peer's text can steer an agent, so this check runs in code, not in the prompt.
SECRET_FOLDERS = {
    ".1password",
    ".aws",
    ".azure",
    ".claude",
    ".codex",
    ".cursor",
    ".docker",
    ".git",
    ".gnupg",
    ".kube",
    ".password-store",
    ".ssh",
    "1password",
    "keychains",
}
SECRET_CONFIG_FOLDERS = {"gcloud", "gh", "op", "pigeon"}
SECRET_NAMES = (
    ".env",
    ".env.*",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pgpass",
    ".pypirc",
    "*.kdbx",
    "*.key",
    "*.p12",
    "*.pem",
    "*.pfx",
    "*credentials*",
    "*service-account*.json",
    "*secret*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "id_rsa*",
)
SAFE_NAMES = {".env.example", ".env.sample", ".env.template"}


def agent_shareable(path: Path, protected: tuple[Path, ...] = ()) -> Path:
    """Return the real file an agent may upload, or refuse a secret.

    The user's terminal flow shows the path and asks first. An agent's tool call
    may be auto-approved, so it gets these hard limits instead. Both the given
    path and its target are checked, so a symlink cannot disguise a secret.
    """
    if not path.is_absolute():
        raise PigeonError("file_path", "Pass an absolute path to the file.")
    try:
        real = path.resolve(strict=True)
    except OSError:
        raise PigeonError("file_read", "Could not read the selected file.") from None
    roots = [root.resolve() for root in protected]
    if any(
        secret_path(candidate) or any(candidate.is_relative_to(root) for root in roots)
        for candidate in (Path(os.path.normpath(path)), real)
    ):
        raise PigeonError(
            "file_refused",
            "Pigeon does not let agents upload credentials, keys, or tool configuration. "
            "If the user really means to share this file, they can run "
            "pigeon attachment upload in their own terminal.",
        )
    return real


def secret_path(path: Path) -> bool:
    parts = [part.lower() for part in path.parts]
    name = parts[-1]
    return (
        any(
            folder == ".config" and following in SECRET_CONFIG_FOLDERS
            for folder, following in zip(parts, parts[1:], strict=False)
        )
        or any(part in SECRET_FOLDERS for part in parts[:-1])
        or (
            name not in SAFE_NAMES
            and any(fnmatch.fnmatchcase(name, pattern) for pattern in SECRET_NAMES)
        )
    )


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
        for part in (folder.parent.parent.parent, folder.parent.parent, folder.parent, folder):
            # A planted symlink would redirect the write out of the private folder.
            if part.is_symlink():
                raise PigeonError("file_write", f"{part} must not be a symlink.")
            part.chmod(0o700)
    except OSError as exc:
        raise PigeonError("file_write", "Could not create the downloads folder.") from exc
    target = folder / safe_filename(headers.get("X-Pigeon-Filename"))
    if target.exists():
        raise PigeonError("file_exists", f"This attachment is already saved at {target}.")
    return save_new(target, data, 0o400)
