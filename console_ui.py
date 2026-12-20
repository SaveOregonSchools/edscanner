"""Read-only queries for public Research Console modules."""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping


def contract_archive(conn: sqlite3.Connection, args: Mapping[str, str]) -> dict:
    """Page through public documents, excluding rejected packages and private fields."""
    query = args.get("q", "").strip()[:120]
    try:
        page = min(1_000_000, max(1, int(args.get("page", "1"))))
    except ValueError:
        page = 1
    size = 25
    rows = conn.execute(
        """
        SELECT d.id, d.title, d.document_type, d.url, d.archived_at,
               d.local_file_path IS NOT NULL AS local_copy,
               d.extracted_text_path IS NOT NULL AS text_copy,
               p.district_name, p.state, p.bargaining_unit_type, p.bargaining_unit_name,
               p.union_name, p.review_status, p.agreement_status, p.current_as_of
        FROM district_contract_documents d
        JOIN district_contract_packages p ON p.id = d.package_id
        WHERE p.review_status != 'rejected'
          AND (:q = '' OR instr(lower(p.district_name), lower(:q))
                       OR instr(lower(d.title), lower(:q))
                       OR instr(lower(p.bargaining_unit_name), lower(:q))
                       OR instr(lower(p.bargaining_unit_type), lower(:q))
                       OR instr(lower(p.union_name), lower(:q)))
        ORDER BY d.id DESC LIMIT :limit OFFSET :offset
        """,
        {"q": query, "limit": size + 1, "offset": (page - 1) * size},
    ).fetchall()
    return {
        "archive_query": query, "archive_page": page, "archive_rows": rows[:size],
        "archive_has_next": len(rows) > size,
    }
