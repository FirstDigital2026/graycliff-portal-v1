from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any
from memory_runtime import object_bytes

BASE_URL = "https://api.smartsheet.com/2.0"
INTEGRATION_SOURCE = "APPLICATION,FirstDigital,GraycliffCloudPortal"


class SmartsheetError(RuntimeError):
    pass


@dataclass
class CacheItem:
    expires_at: float
    value: Any
    size: int = 0


class SmartsheetClient:
    def __init__(self, token: str | None = None, ttl: int = 60):
        self.token = token or os.getenv("SMARTSHEET_ACCESS_TOKEN", "")
        self.ttl = ttl
        self._cache: dict[str, CacheItem] = {}
        self._lock = threading.RLock()
        self.cache_entries = 8
        self.cache_bytes = 16 * 1024 * 1024
        self.cache_item_bytes = 8 * 1024 * 1024

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Any | None = None,
        query: dict[str, Any] | None = None,
        retries: int = 5,
    ) -> Any:
        if not self.enabled:
            raise SmartsheetError("SMARTSHEET_ACCESS_TOKEN is not configured.")

        url = BASE_URL.rstrip("/") + "/" + path.lstrip("/")
        if query:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in query.items() if v is not None},
                doseq=True,
            )

        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "smartsheet-integration-source": INTEGRATION_SOURCE,
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        for attempt in range(retries):
            try:
                with urllib.request.urlopen(req, timeout=90) as response:
                    raw = response.read()
                    return json.loads(raw.decode("utf-8")) if raw else {}
            except urllib.error.HTTPError as exc:
                payload = exc.read().decode("utf-8", errors="replace")
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    retry_after = exc.headers.get("Retry-After")
                    wait = float(retry_after) if retry_after else min(2 ** attempt, 12)
                    time.sleep(wait)
                    continue
                raise SmartsheetError(
                    f"{method} {path} failed ({exc.code}): {payload[:1200]}"
                ) from exc
            except urllib.error.URLError as exc:
                if attempt < retries - 1:
                    time.sleep(min(2 ** attempt, 12))
                    continue
                raise SmartsheetError(f"Unable to reach Smartsheet: {exc}") from exc
        raise SmartsheetError(f"{method} {path} failed after retries.")

    def invalidate(self, prefix: str = "") -> None:
        with self._lock:
            if not prefix:
                self._cache.clear()
            else:
                for key in list(self._cache):
                    if key.startswith(prefix):
                        self._cache.pop(key, None)

    def get_sheet(self, sheet_id: int, *, force: bool = False) -> dict[str, Any]:
        key = f"sheet:{sheet_id}"
        now = time.time()
        with self._lock:
            for expired in [k for k,v in self._cache.items() if v.expires_at <= now]:
                self._cache.pop(expired, None)
            cached = self._cache.get(key)
            if not force and cached and cached.expires_at > now:
                self._cache.pop(key)
                self._cache[key] = cached
                return cached.value
            self._cache.pop(key, None)

        value = self._request(
            "GET",
            f"/sheets/{sheet_id}",
            query={"include": "attachments,discussions", "exclude": "filteredOutRows"},
        )
        size = object_bytes(value, self.cache_item_bytes)
        with self._lock:
            if self.ttl > 0 and size <= self.cache_item_bytes:
                self._cache.pop(key, None)
                while self._cache and (len(self._cache) >= self.cache_entries or sum(v.size for v in self._cache.values()) + size > self.cache_bytes):
                    self._cache.pop(next(iter(self._cache)))
                self._cache[key] = CacheItem(time.time() + self.ttl, value, size)
        return value

    def get_column(self, sheet_id: int, column_id: int) -> dict[str, Any]:
        return self._request("GET", f"/sheets/{sheet_id}/columns/{column_id}")

    def list_reports(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/reports", query={"pageSize": 100})
        return payload.get("data", [])

    def create_report(self, body: dict[str, Any]) -> dict[str, Any]:
        result = self._request("POST", "/reports", body=body)
        return result.get("result", result)

    def list_sheets(self) -> list[dict[str, Any]]:
        # The account has more than 100 sheets. The old call only returned the
        # first page, so existing technician sheets could fall outside the
        # result set and be recreated on every scheduled sync.
        payload = self._request("GET", "/sheets", query={"includeAll": "true"})
        return payload.get("data", [])

    def create_sheet_in_workspace(self, workspace_id: int, body: dict[str, Any]) -> dict[str, Any]:
        result = self._request("POST", f"/workspaces/{workspace_id}/sheets", body=body)
        return result.get("result", result)

    def add_columns(self, sheet_id: int, columns: list[dict[str, Any]]) -> Any:
        result = self._request("POST", f"/sheets/{sheet_id}/columns", body=columns)
        self.invalidate(f"sheet:{sheet_id}")
        return result

    def delete_row(self, sheet_id: int, row_id: int) -> Any:
        result = self._request(
            "DELETE",
            f"/sheets/{sheet_id}/rows",
            query={"ids": str(row_id), "ignoreRowsNotFound": "true"},
        )
        self.invalidate(f"sheet:{sheet_id}")
        return result

    def attach_file_to_row(
        self,
        sheet_id: int,
        row_id: int,
        *,
        filename: str,
        mime_type: str,
        data: bytes,
    ) -> Any:
        boundary = "----FirstDigitalSmartsheetBoundary"
        safe_name = filename.replace('"', "")
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: {mime_type or 'application/octet-stream'}\r\n\r\n"
        ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")

        url = BASE_URL.rstrip("/") + f"/sheets/{sheet_id}/rows/{row_id}/attachments"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "smartsheet-integration-source": INTEGRATION_SOURCE,
        }
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=180) as response:
                raw = response.read()
                result = json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8", errors="replace")
            raise SmartsheetError(
                f"POST row attachment failed ({exc.code}): {payload[:1200]}"
            ) from exc
        self.invalidate(f"sheet:{sheet_id}")
        return result


    def add_row_comment(self, sheet_id: int, row_id: int, text: str) -> Any:
        result = self._request(
            "POST",
            f"/sheets/{sheet_id}/rows/{row_id}/discussions",
            body={"comment": {"text": text}},
        )
        self.invalidate(f"sheet:{sheet_id}")
        return result.get("result", result)

    def list_row_discussions(self, sheet_id: int, row_id: int) -> list[dict[str, Any]]:
        payload = self._request(
            "GET",
            f"/sheets/{sheet_id}/rows/{row_id}/discussions",
            query={"includeAll": "true"},
        )
        if not isinstance(payload, dict):
            return []
        return payload.get("data", payload.get("result", []))

    def delete_attachment(self, sheet_id: int, attachment_id: int) -> Any:
        result = self._request(
            "DELETE",
            f"/sheets/{sheet_id}/attachments/{attachment_id}",
        )
        self.invalidate(f"sheet:{sheet_id}")
        return result

    def update_column(self, sheet_id: int, column_id: int, body: dict[str, Any]) -> Any:
        result = self._request("PUT", f"/sheets/{sheet_id}/columns/{column_id}", body=body)
        self.invalidate(f"sheet:{sheet_id}")
        return result

    def add_row(self, sheet_id: int, values: dict[str, Any]) -> dict[str, Any]:
        sheet = self.get_sheet(sheet_id)
        columns = {c["title"]: c["id"] for c in sheet.get("columns", [])}
        cells = [
            {"columnId": columns[title], "value": value}
            for title, value in values.items()
            if title in columns and value not in (None, "")
        ]
        result = self._request(
            "POST",
            f"/sheets/{sheet_id}/rows",
            body=[{"toBottom": True, "cells": cells}],
        )
        self.invalidate(f"sheet:{sheet_id}")
        rows = result.get("result", [])
        return rows[0] if rows else {}

    def update_row(self, sheet_id: int, row_id: int, values: dict[str, Any]) -> Any:
        sheet = self.get_sheet(sheet_id)
        columns = {c["title"]: c["id"] for c in sheet.get("columns", [])}
        cells = [
            {"columnId": columns[title], "value": value}
            for title, value in values.items()
            if title in columns
        ]
        result = self._request(
            "PUT",
            f"/sheets/{sheet_id}/rows",
            body=[{"id": row_id, "cells": cells}],
        )
        self.invalidate(f"sheet:{sheet_id}")
        return result

    def list_row_attachments(self, sheet_id: int, row_id: int) -> list[dict[str, Any]]:
        """Return the complete row or fail for a retry, never a partial page."""
        path = f"/sheets/{sheet_id}/rows/{row_id}/attachments"
        files, seen = [], set()
        total = pages = None
        page = 1
        while True:
            payload = self._request("GET", path, query={"page": page, "pageSize": 100})
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                raise SmartsheetError("Invalid row attachment response.")
            batch = payload["data"]
            try:
                for field in ("pageNumber", "totalCount", "pageSize", "totalPages"):
                    if field in payload and not str(payload[field]).isdecimal():
                        raise ValueError("Expected a nonnegative integer.")
                reported = int(payload.get("pageNumber", page))
                count = int(payload["totalCount"]) if "totalCount" in payload else total
                size = int(payload.get("pageSize", 100))
                last = int(payload["totalPages"]) if "totalPages" in payload else pages
            except (TypeError, ValueError) as exc:
                raise SmartsheetError("Invalid attachment pagination.") from exc
            # An empty new row can be reported as page zero of zero, even
            # when page one was requested. Never accept this on a later page.
            if (page == 1 and not batch and reported in (0, 1)
                    and ((count == 0 and last in (None, 0, 1))
                         or (count is None and last == 0))):
                return []
            if (reported != page or size < 1 or total is not None and count != total
                    or pages is not None and last != pages
                    or last is not None and (last < page or page > 1 and not batch)):
                raise SmartsheetError("Attachment pagination changed during retrieval.")
            total, pages = count, last
            for attachment in batch:
                aid = str(attachment.get("id", "")) if isinstance(attachment, dict) else ""
                if not aid.isdecimal() or aid in seen:
                    raise SmartsheetError("Missing or repeated row attachment ID.")
                seen.add(aid)
                files.append(attachment)
            if pages is not None:
                done = page >= pages
            elif total is not None:
                done = len(files) >= total
            else:
                done = len(batch) < size
            if done:
                if total is not None and len(files) != total:
                    raise SmartsheetError("Incomplete attachment count. Retry the row.")
                return files
            if not batch or page >= 1000:
                raise SmartsheetError("Incomplete attachment pages. Retry the row.")
            page += 1

    def download_attachment(
        self,
        sheet_id: int,
        attachment_id: int,
    ) -> tuple[bytes, str, str]:
        # Smartsheet's current API requires the containing sheet ID when
        # retrieving an attachment's temporary download URL.
        meta = self._request(
            "GET",
            f"/sheets/{sheet_id}/attachments/{attachment_id}",
        )
        url = meta.get("url")
        if not url:
            raise SmartsheetError("Attachment download URL was not returned.")

        with urllib.request.urlopen(url, timeout=120) as response:
            data = response.read()

        return (
            data,
            meta.get("name", "attachment"),
            meta.get("mimeType", "application/octet-stream"),
        )


def rows_as_records(sheet: dict[str, Any]) -> list[dict[str, Any]]:
    columns = {int(c["id"]): c["title"] for c in sheet.get("columns", [])}
    records: list[dict[str, Any]] = []
    for row in sheet.get("rows", []):
        record: dict[str, Any] = {
            "_row_id": int(row["id"]),
            "_attachments": row.get("attachments", []),
        }
        for cell in row.get("cells", []):
            title = columns.get(int(cell.get("columnId", 0)))
            if not title:
                continue
            value = cell.get("value")
            if value is None:
                value = cell.get("displayValue", "")
            record[title] = value
        records.append(record)
    return records
