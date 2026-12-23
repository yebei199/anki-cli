"""media.digests: what a mirror of the media folder compares its files with."""

from __future__ import annotations

import base64
import hashlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from conftest import Client


def test_media_digests(client: Client) -> None:
    def store(name: str, text: bytes, collision: str = "error") -> None:
        data = base64.b64encode(text).decode()
        client.operation(
            "media.store",
            filename=name,
            source={"data": data},
            collision=collision,
        )

    def digests(filenames: list[str] | None = None) -> dict[str, tuple[int, str]]:
        found = (
            client.rpc("media.digests")
            if filenames is None
            else client.rpc("media.digests", filenames=filenames)
        )
        return {item["filename"]: (item["size"], item["sha256"]) for item in found}

    def of(text: bytes) -> tuple[int, str]:
        return len(text), hashlib.sha256(text).hexdigest()

    store("a.txt", b"one")
    store("音.txt", b"two")
    assert digests() == {"a.txt": of(b"one"), "音.txt": of(b"two")}
    assert digests(filenames=["音.txt", "gone.txt"]) == {"音.txt": of(b"two")}
    # the same size, another content, then gone
    store("a.txt", b"six", collision="replace")
    assert digests(filenames=["a.txt"]) == {"a.txt": of(b"six")}
    client.rpc("media.delete", filename="a.txt")
    assert digests() == {"音.txt": of(b"two")}
