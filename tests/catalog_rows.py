"""Read active catalog ownership for assertions after a refresh."""


def catalog_index(conn):
    return {(p, catalog): cid for p, catalog, cid in conn.execute("""
        SELECT provider, catalog_id, canonical_id FROM track_provider_bindings
        WHERE status='active' AND catalog_id IS NOT NULL AND trim(catalog_id) != ''
    """)}
