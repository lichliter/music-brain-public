"""Seed historical Like claims for the shared Like and split tests."""


def store_claims(conn, provider, scope, rows):
    conn.executemany(
        """INSERT INTO like_fallback_claims
           (provider,scope,physical_catalog_id,logical_canonical_id,binding_canonical_id,
            representation,group_id,group_revision,library_item_id)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        [(provider, scope, row["catalog_id"], row["canonical_id"], row["binding_canonical_id"],
          row["representation"], row.get("group_id"), row.get("group_revision"),
          row.get("library_item_id")) for row in rows if row.get("representation")],
    )
