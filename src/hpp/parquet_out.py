"""Write price rows to Parquet in batches, so memory stays flat however big the file is."""
from collections.abc import Iterable
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from hpp.parse import COLUMNS, NUMERIC

SCHEMA = pa.schema(
    [("system_id", pa.string()), ("source_file", pa.string())]
    + [(c, pa.list_(pa.string()) if c == "codes" else pa.float64() if c in NUMERIC else pa.string())
       for c in COLUMNS]
    + [("price_status", pa.string()), ("effective_price", pa.float64()), ("issues", pa.list_(pa.string()))]
)
BATCH = 50_000


def write(rows: Iterable[dict], path: Path, system_id: str, source_file: str,
          max_rows: int | None = None) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n, batch = 0, []
    with pq.ParquetWriter(path, SCHEMA, compression="zstd") as w:
        for row in rows:
            batch.append({"system_id": system_id, "source_file": source_file, **row})
            n += 1
            if len(batch) >= BATCH:
                w.write_table(pa.Table.from_pylist(batch, schema=SCHEMA))
                batch = []
            if max_rows and n >= max_rows:
                break
        if batch:
            w.write_table(pa.Table.from_pylist(batch, schema=SCHEMA))
    return n
