"""Zotero integration.

Two backends are supported, selected by config key ``zotero_mode``:

* ``"local"`` (default) — push directly into the **running Zotero app** via its
  built-in Connector HTTP server (default ``http://localhost:23119``). Requires
  no API key and does not touch the cloud; items + PDF land in the local library
  immediately. This is what lets a locally-running Zotero MCP plugin see the
  paper right after download.
* ``"web"`` — push to the Zotero **Web API** (``api.zotero.org``) using
  ``zotero_api_key`` + ``zotero_library_id``; syncs down to the local app.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from .log import get_logger

log = get_logger()


def _get_zotero_config(config: dict[str, Any]) -> tuple[str, str] | None:
    """Get Zotero API key and library info from config."""
    api_key = config.get("zotero_api_key", "")
    library_type = config.get("zotero_library_type", "user")  # "user" or "group"
    library_id = config.get("zotero_library_id", "")

    if not api_key:
        return None
    return api_key, f"{library_type}s/{library_id}" if library_id else ""


def push_to_zotero(
    doi: str,
    pdf_path: Path | None,
    config: dict[str, Any],
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Push a paper and its PDF to Zotero.

    Dispatches to the local-connector or Web-API backend based on the
    ``zotero_mode`` config key (default ``"local"``).

    Returns dict with success status and zotero_key if successful.
    """
    mode = str(config.get("zotero_mode") or "local").strip().lower()
    if mode == "web":
        return push_to_zotero_web(doi, pdf_path, config, metadata)
    return push_to_zotero_local(doi, pdf_path, config, metadata)


def push_to_zotero_web(
    doi: str,
    pdf_path: Path | None,
    config: dict[str, Any],
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Push a paper and its PDF to the Zotero Web API (api.zotero.org).

    Returns dict with success status and zotero_key if successful.
    """
    import requests

    creds = _get_zotero_config(config)
    if not creds:
        return {"success": False, "error": "Zotero API key not configured"}

    api_key, library_path = creds
    if not library_path:
        return {"success": False, "error": "Zotero library_id not configured"}

    base_url = f"https://api.zotero.org/{library_path}"
    headers = {
        "Zotero-API-Key": api_key,
        "Content-Type": "application/json",
    }

    # Build item from metadata or DOI
    if metadata:
        item_data = _metadata_to_zotero_item(metadata, doi)
    else:
        # Use DOI to create a minimal item
        item_data = {
            "itemType": "journalArticle",
            "DOI": doi,
            "url": f"https://doi.org/{doi}",
        }

    # Create item
    try:
        resp = requests.post(
            f"{base_url}/items",
            headers=headers,
            json={"items": [item_data]},
            timeout=30,
        )
        if resp.status_code not in (200, 201):
            return {"success": False, "error": f"Zotero API error: {resp.status_code}"}

        result = resp.json()
        if not result.get("successful"):
            return {"success": False, "error": "No successful items"}

        zotero_key = list(result["successful"].keys())[0] if result["successful"] else None
        if not zotero_key:
            return {"success": False, "error": "No key returned"}

        log.info(f"Zotero: created item {zotero_key}")

        # Upload PDF attachment if available
        if pdf_path and pdf_path.exists():
            _upload_attachment(base_url, headers, zotero_key, pdf_path)

        return {"success": True, "zotero_key": zotero_key}

    except Exception as e:
        return {"success": False, "error": str(e)}


def _metadata_to_zotero_item(msg: dict[str, Any], doi: str) -> dict[str, Any]:
    """Convert Crossref metadata to Zotero item format."""
    item: dict[str, Any] = {
        "itemType": "journalArticle",
        "DOI": doi,
        "url": f"https://doi.org/{doi}",
    }

    # Title
    titles = msg.get("title", [])
    if titles:
        item["title"] = titles[0] if isinstance(titles, list) else titles

    # Authors
    authors = msg.get("author", [])
    if authors:
        creators = []
        for a in authors:
            creators.append({
                "creatorType": "author",
                "firstName": a.get("given", ""),
                "lastName": a.get("family", ""),
            })
        item["creators"] = creators

    # Journal
    container = msg.get("container-title", [])
    if container:
        item["publicationTitle"] = container[0]

    # Year
    parts = msg.get("published-print", msg.get("published-online", msg.get("created", {})))
    date_parts = parts.get("date-parts", [[]]) if isinstance(parts, dict) else [[]]
    if date_parts and date_parts[0]:
        item["date"] = str(date_parts[0][0])

    # Volume, Issue, Pages
    if msg.get("volume"):
        item["volume"] = str(msg["volume"])
    if msg.get("issue"):
        item["issue"] = str(msg["issue"])
    if msg.get("page"):
        item["pages"] = msg["page"]

    # Abstract
    if msg.get("abstract"):
        import re
        item["abstractNote"] = re.sub(r"<[^>]+>", "", msg["abstract"]).strip()

    return item


def _upload_attachment(
    base_url: str,
    headers: dict[str, str],
    parent_key: str,
    pdf_path: Path,
) -> bool:
    """Upload a PDF as an attachment to a Zotero item."""
    import requests

    try:
        # Create attachment item
        attachment_data = {
            "itemType": "attachment",
            "linkMode": "imported",
            "contentType": "application/pdf",
            "filename": pdf_path.name,
            "parentItem": parent_key,
        }

        resp = requests.post(
            f"{base_url}/items",
            headers=headers,
            json={"items": [attachment_data]},
            timeout=30,
        )
        if resp.status_code not in (200, 201):
            log.warning(f"Zotero: attachment item creation failed: {resp.status_code}")
            return False

        result = resp.json()
        att_key = list(result.get("successful", {}).keys())[0] if result.get("successful") else None
        if not att_key:
            return False

        # Upload the file
        upload_headers = {
            "Zotero-API-Key": headers["Zotero-API-Key"],
            "Content-Type": "application/octet-stream",
            "If-None-Match": "*",
        }
        with pdf_path.open("rb") as f:
            resp = requests.post(
                f"{base_url}/items/{att_key}/file",
                headers=upload_headers,
                data=f,
                timeout=120,
            )

        if resp.status_code in (200, 201, 204):
            log.info(f"Zotero: uploaded PDF {pdf_path.name}")
            return True
        else:
            log.warning(f"Zotero: file upload failed: {resp.status_code}")
            return False

    except Exception as e:
        log.warning(f"Zotero: attachment error: {e}")
        return False


# ---------------------------------------------------------------------------
# Local backend: push into the running Zotero app via the Connector HTTP server
# ---------------------------------------------------------------------------

_CONNECTOR_HEADERS = {
    "X-Zotero-Connector-API-Version": "3.0",
    "User-Agent": "scansci-pdf-connector/1.0",
}


def _local_base(config: dict[str, Any]) -> str:
    return str(config.get("zotero_local_url") or "http://localhost:23119").rstrip("/")


def _connector_item(doi: str, metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Build a Connector-shaped item (needs an ``id`` plus list fields)."""
    if metadata:
        item = _metadata_to_zotero_item(metadata, doi)
    else:
        item = {"itemType": "journalArticle", "DOI": doi, "url": f"https://doi.org/{doi}"}
    item["id"] = str(uuid.uuid4())
    for field in ("tags", "notes", "attachments", "seeAlso"):
        item.setdefault(field, [])
    return item


def _resolve_local_target(
    base: str, config: dict[str, Any]
) -> tuple[str, str, str | None]:
    """Resolve the save target to a Connector treeViewID.

    Returns ``(treeViewID, display_name, warning)``. Defaults to ``"L1"``
    (My Library root) so downloads never land in a random selected library.
    ``zotero_local_collection`` may be a literal treeViewID ("C63"/"L1") or a
    collection name resolved against the current library's targets.
    """
    import requests

    want = str(config.get("zotero_local_collection") or "").strip()
    if not want:
        return "L1", "My Library", None
    if re.fullmatch(r"[LC]\d+", want):
        return want, want, None
    try:
        resp = requests.post(
            f"{base}/connector/getSelectedCollection",
            headers={**_CONNECTOR_HEADERS, "Content-Type": "application/json"},
            json={},
            timeout=10,
        )
        if resp.ok:
            for target in resp.json().get("targets", []):
                if target.get("name") == want:
                    return target["id"], want, None
    except Exception:
        pass
    return "L1", "My Library", f"Collection '{want}' not found; saved to My Library root"


def _find_local_item_key(base: str, doi: str) -> str | None:
    """Best-effort lookup of the created item's key in My Library by DOI."""
    import requests

    if not doi:
        return None
    try:
        resp = requests.get(
            f"{base}/api/users/0/items",
            params={"sort": "dateAdded", "direction": "desc", "limit": 10},
            timeout=10,
        )
        if resp.ok:
            for it in resp.json():
                data = it.get("data", {})
                if str(data.get("DOI", "")).lower() == doi.lower():
                    return data.get("key")
    except Exception:
        pass
    return None


def push_to_zotero_local(
    doi: str,
    pdf_path: Path | None,
    config: dict[str, Any],
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Push a paper and its PDF into the running Zotero app (no API key needed).

    Flow (all within one Connector session):
      1. ``/connector/saveItems``     — create the journal-article item
      2. ``/connector/updateSession`` — relocate it to the configured target
      3. ``/connector/saveAttachment``— stream the local PDF as a child attachment
    """
    import requests

    base = _local_base(config)
    json_headers = {**_CONNECTOR_HEADERS, "Content-Type": "application/json"}

    # Connectivity check — fail fast with an actionable message
    try:
        ping = requests.post(
            f"{base}/connector/ping", headers=json_headers, json={}, timeout=8
        )
        if not ping.ok:
            return {
                "success": False,
                "error": f"Zotero local connector unreachable ({ping.status_code}). Is Zotero running?",
            }
    except Exception as e:
        return {
            "success": False,
            "error": f"Zotero local connector unreachable: {e}. Is Zotero running at {base}?",
        }

    session_id = str(uuid.uuid4())
    item = _connector_item(doi, metadata)
    item_id = item["id"]

    # 1) Create the item
    try:
        resp = requests.post(
            f"{base}/connector/saveItems",
            headers=json_headers,
            json={"sessionID": session_id, "uri": item.get("url", ""), "items": [item]},
            timeout=30,
        )
    except Exception as e:
        return {"success": False, "error": f"saveItems failed: {e}"}
    if resp.status_code not in (200, 201):
        return {
            "success": False,
            "error": f"saveItems error: {resp.status_code} {resp.text[:200]}",
        }

    # 2) Relocate to the configured library/collection (non-fatal on failure)
    target, target_name, warning = _resolve_local_target(base, config)
    try:
        body: dict[str, Any] = {"sessionID": session_id, "target": target}
        tag = str(config.get("zotero_local_tag") or "").strip()
        if tag:
            body["tags"] = tag
        requests.post(
            f"{base}/connector/updateSession", headers=json_headers, json=body, timeout=15
        )
    except Exception as e:
        log.warning(f"Zotero: updateSession failed (item still saved): {e}")

    # 3) Attach the PDF
    attached = False
    attach_warning: str | None = None
    if pdf_path and Path(pdf_path).exists():
        try:
            x_metadata = json.dumps(
                {
                    "sessionID": session_id,
                    "parentItemID": item_id,
                    "title": (item.get("title") or Path(pdf_path).stem)[:255],
                    "url": item.get("url", f"https://doi.org/{doi}"),
                }
            )
            with open(pdf_path, "rb") as fh:
                payload = fh.read()
            att = requests.post(
                f"{base}/connector/saveAttachment",
                params={"sessionID": session_id},
                headers={
                    **_CONNECTOR_HEADERS,
                    "Content-Type": "application/pdf",
                    "X-Metadata": x_metadata,
                },
                data=payload,
                timeout=180,
            )
            attached = att.status_code in (200, 201)
            if not attached:
                attach_warning = f"attachment failed: {att.status_code} {att.text[:150]}"
        except Exception as e:
            attach_warning = f"attachment error: {e}"
        if attach_warning:
            log.warning(f"Zotero: {attach_warning}")

    zotero_key = _find_local_item_key(base, doi)
    log.info(f"Zotero(local): saved item to {target_name} (attached={attached})")

    result: dict[str, Any] = {
        "success": True,
        "mode": "local",
        "library": target_name,
        "attached": attached,
    }
    if zotero_key:
        result["zotero_key"] = zotero_key
    if attach_warning:
        result["attachment_warning"] = attach_warning
    if warning:
        result["warning"] = warning
    return result
