"""宿主机只预览文本，复杂格式保留原始字节交给沙箱。"""
import csv
import json
from io import StringIO
from pathlib import Path


def preview(filename: str, content: bytes, *, view="auto", offset=None, limit=None) -> dict:
    if view not in ("auto", "text", "table"):
        raise ValueError("view 须为 auto、text 或 table")
    if offset is not None or limit is not None:
        if view == "table":
            raise ValueError("表格预览不支持文本分页")
        view = "text"
    offset = 0 if offset is None else offset
    limit = 4000 if limit is None else limit
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 4000:
        raise ValueError("offset 须为非负整数，limit 须为 1 至 4000 的整数")

    info = {"filename": filename, "size_bytes": len(content)}
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None
    if (text is None or content.startswith((b"%PDF-", b"PK\x03\x04", b"GIF87a", b"GIF89a"))
            or any(ord(c) < 32 and c not in "\t\n\r\f" for c in text)):
        return {**info, "kind": "binary", "requires_sandbox": True}

    suffix = Path(filename).suffix.lower()
    if view == "table" or (view == "auto" and suffix in {".csv", ".tsv", ".psv"}):
        try:
            return {**info, **table_preview(text, suffix)}
        except csv.Error as error:
            if view == "table":
                raise ValueError(f"无法解析表格：{error}") from error

    end = offset + limit
    result = {**info, "kind": "text", "content": text[offset:end], "offset": offset,
              "next_offset": end if end < len(text) else None}
    if view == "auto" and text.lstrip().startswith(("{", "[")):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return result
        result.update(kind="json", root="object" if isinstance(data, dict) else "array", count=len(data))
    return result


def table_preview(text: str, suffix: str) -> dict:
    # 以首行作为列名，按记录计数，允许引号内换行。
    first = text.partition("\n")[0]
    delimiter = {".tsv": "\t", ".psv": "|"}.get(suffix, ",")
    if delimiter not in first:
        delimiter = next((d for d in ("\t", ";", "|", ",") if d in first), delimiter)
    rows = (row for row in csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True) if row)
    columns = next(rows, [])
    sample = []
    count = 0
    for row in rows:
        count += 1
        if count <= 5:
            sample.append([cell[:80] for cell in row[:12]])
    return {"kind": "table", "delimiter": delimiter, "columns": [c[:80] for c in columns[:12]],
            "column_count": len(columns), "row_count": count, "rows_preview": sample,
            "preview_limits": {"rows": 5, "columns": 12, "characters_per_cell": 80}}
