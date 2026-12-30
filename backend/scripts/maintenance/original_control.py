"""Install original document views only in an empty candidate control catalog."""

from app.database import json_bodies as jb, originals as doc


def install(c, scans):
    for table in (jb.BODY, jb.HISTORY):
        if c.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError(f"not an empty candidate: {table}")
    for name in jb.FIELDS:
        c.execute(f"DROP VIEW {name}")
    c.execute(f"""
        DROP TABLE {jb.HISTORY};
        DROP TABLE {jb.BODY};
        CREATE TABLE {doc.INDEX} (
            id BIGINT PRIMARY KEY DEFAULT nextval('{jb.SEQUENCE}'),
            digest VARCHAR NOT NULL UNIQUE,
            body JSON, pdf BLOB,
            is_part BOOLEAN NOT NULL DEFAULT false,
            storage VARCHAR NOT NULL DEFAULT 'local',
            CHECK (
                (storage='sealed' AND id<>0 AND NOT is_part AND body IS NULL AND pdf IS NULL)
                OR (storage='recipe' AND id>0 AND NOT is_part AND body IS NULL AND pdf IS NULL)
                OR (storage='local' AND id>0 AND (
                    (is_part AND body IS NULL AND pdf IS NULL) OR
                    (NOT is_part AND ((body IS NULL) <> (pdf IS NULL)) AND
                     sha256(({jb.hydrated("")})::VARCHAR)=digest)
                ))
            )
        );
        CREATE TABLE {doc.BLOCKS} (
            slot INTEGER PRIMARY KEY CHECK (slot<0),
            digest BLOB UNIQUE NOT NULL,
            content BLOB NOT NULL,
            CHECK (unhex(sha256(content))=digest)
        );
        CREATE TABLE {doc.RECIPES} (
            id BIGINT PRIMARY KEY CHECK (id>0),
            family VARCHAR NOT NULL CHECK (family IN ('filing','response','parameters')),
            gaps BLOB[] NOT NULL, slots INTEGER[] NOT NULL,
            CHECK (len(gaps)=len(slots)+1 AND len(slots)>0)
        );
        INSERT INTO {doc.INDEX}(id,digest,is_part,storage)
        SELECT id,digest,is_part,CASE WHEN is_part THEN 'local' ELSE 'sealed' END
        FROM src.{jb.BODY}
    """)
    for name, query in doc.view_queries(scans).items():
        c.execute(f"CREATE VIEW {name} AS {query}")
    for name in jb.FIELDS:
        c.execute(jb.view_sql(name, evidence=True, unified=True))


def uninstall(c):
    """Remove only empty COPY SCHEMA structures during explicit reference restoration."""
    for name in doc.TABLES:
        if c.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone():
            raise ValueError("expected empty restore destination")
    for name in (jb.BODY, jb.HISTORY, "metadata.original_payload",
                 "metadata.original_dictionaries"):
        c.execute(f"DROP VIEW {name}")
    for name in doc.TABLES:
        c.execute(f"DROP TABLE {name}")
