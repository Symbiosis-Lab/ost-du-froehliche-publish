"""Transfer newly filed moss pages to the private review folder, never to Git."""
from pathlib import Path
import json
import os
import re
import subprocess
import tomllib


def deliver(vault, folder, dav):
    # Keep a receipt outside the editable inbox. Moving or editing a page must
    # never make an earlier submission appear again.
    receipts = vault / ".moss/data/forms/delivered"
    receipts.mkdir(parents=True, exist_ok=True)
    added = 0
    for page in sorted((vault / "Eingang").rglob("*.md")):
        rel = page.relative_to(vault)
        if rel.parent.as_posix() not in ("Eingang", "Eingang/Zurückgestellt"):
            continue
        if page.is_symlink() or page.resolve() != vault.resolve() / rel:
            raise ValueError("Unexpected inbox link")
        data = page.read_bytes()
        front = data.split(b"\n---\n", 1)
        match = re.search(rb"(?m)^entry: ([0-9]+)$", front[0])
        if not data.startswith(b"---\n") or len(front) != 2 or not match:
            raise ValueError("Expected a moss entry")
        receipt = receipts / match[1].decode()
        if receipt.exists():
            continue
        target = f"{folder}/{rel.as_posix()}"
        status, _ = dav("PUT", target, data, {"If-None-Match": "*"})
        if status not in (201, 412) or dav("GET", target) != (200, data):
            raise RuntimeError("Inbox write could not be verified. Existing files are never replaced.")
        receipt.touch()
        added += 1
    return added


def pull(vault, folder, dav):
    config = tomllib.loads((vault / ".moss/config.toml").read_text())
    if (config["deploy"]["moss"]["site"] != os.environ["REVIEW_SITE"]
            or config["site"]["search_engines"] is not False
            or not config.get("forms")
            or any(f.get("inbox") != "Eingang" for f in config["forms"].values())):
        raise ValueError("Expected a noindex review vault with a private inbox")
    result = subprocess.run([os.environ["MOSS"], "data", "pull", str(vault), "forms"],
                            check=True, capture_output=True)
    if not isinstance(json.loads(result.stdout).get("forms"), int):
        raise RuntimeError("Form pull failed")
    return deliver(vault, folder, dav)
