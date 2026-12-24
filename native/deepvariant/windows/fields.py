"""Report field changes in the ordered, single-sample pairs from qualify.py."""

import argparse
import json
from collections import Counter
from itertools import zip_longest
from pathlib import Path


def fields(record: str) -> dict[str, str]:
    body = record.rstrip("\r\n")
    columns = body.split("\t")
    names = "CHROM POS ID REF ALT QUAL FILTER INFO FORMAT".split()
    if len(columns) != 10:
        raise ValueError("Expected one sample per record")
    result = dict(zip(names, columns[:9], strict=True))
    result["line ending"] = record[len(body) :]
    keys = [f"sample.{name}" for name in columns[8].split(":")]
    values = columns[9].split(":")
    if len(keys) != len(set(keys)) or len(values) > len(keys):
        raise ValueError("Invalid FORMAT or sample fields")
    # Trailing sample fields may be absent rather than marked missing with '.'.
    result.update(zip(keys[: len(values)], values, strict=True))
    return result


def summarize(path: Path) -> None:
    counts: Counter[str] = Counter()
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            pair = json.loads(line)
            for i, (left, right) in enumerate(zip_longest(pair["left"], pair["right"])):
                if left == right:
                    continue
                if left is None or right is None:
                    field = "added" if left is None else "removed"
                    counts[field] += 1
                    print(pair["pos"], i, field)
                    continue
                before, after = fields(left), fields(right)
                for key in sorted(before.keys() | after.keys()):
                    if before.get(key) != after.get(key):
                        counts[key] += 1
                        print(
                            pair["pos"],
                            i,
                            key,
                            repr(before.get(key)),
                            repr(after.get(key)),
                        )
    print(path.name, json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", type=Path)
    for report in parser.parse_args().reports:
        summarize(report)
