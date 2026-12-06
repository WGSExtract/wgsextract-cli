"""Contract and failure-mode tests for /v1/library/suggest (#2276)."""

from __future__ import annotations

import io
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.server import library_suggest
from wgsextract_cli.server.library_suggest_http import ComparisonSlot

ROOT = Path(__file__).resolve().parents[1]
RESPONSES_SCHEMA = json.loads(
    (
        ROOT
        / "src"
        / "wgsextract_cli"
        / "assets"
        / "schemas"
        / "wgsextract.server.responses.1.schema.json"
    ).read_text(encoding="utf-8")
)
SUGGESTION_VALIDATOR = Draft202012Validator(
    {**RESPONSES_SCHEMA, "$ref": "#/$defs/LibrarySuggestion"}
)

_VALID_NO_MATCH = {
    "status": "no_match",
    "reason": None,
    "compared": 1,
    "matches": [],
    "incomplete": False,
}


def _browse_root(client: Client, work: Path) -> str:
    status, listing = client.request("GET", "/browse")
    assert status == 200, listing
    return str(
        next(
            entry["root"] for entry in listing["entries"] if entry["name"] == work.name
        )
    )


def _write_worker(path: Path, body: str) -> list[str]:
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def test_2276_schema_requires_status_and_validates_live_responses(
    tmp_path: Path, work: Path
) -> None:
    definition = RESPONSES_SCHEMA["$defs"]["LibrarySuggestion"]
    assert "status" in definition["required"]
    assert list(SUGGESTION_VALIDATOR.iter_errors({}))

    (work / "reads.bam").write_bytes(b"synthetic")
    with _serve(
        tmp_path,
        [work],
        browse_roots=[work],
        comparison_slot=ComparisonSlot(time_limit=60.0),
    ) as client:
        root = _browse_root(client, work)
        status, preview = client.request(
            "POST",
            "/library/suggest",
            {"root": root, "path": "reads.bam", "id": str(uuid4())},
        )
        assert status == 200, preview
        SUGGESTION_VALIDATOR.validate(preview)
        assert preview["status"] == "insufficient_data"
        assert preview["reason"] == "unsupported_format"


@pytest.mark.parametrize(
    ("stdout_expr", "stderr_text", "exit_code"),
    [
        ("json.dumps({})", "", 0),
        (
            "json.dumps({'reason': None, 'compared': 0, 'matches': [], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': 'unexpected', 'reason': None, 'compared': 0, 'matches': [], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': [], 'reason': None, 'compared': 0, 'matches': [], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': 'insufficient_data', 'reason': {}, 'compared': 0, 'matches': [], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': 'no_match', 'reason': None, 'compared': True, 'matches': [], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': 'match', 'reason': None, 'compared': 1, 'matches': [{'person_id': 'p1'}], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': 'match', 'reason': None, 'compared': 1, 'matches': [{'person_id': 'p1', 'confidence': 'strong_similarity', 'shared_sites': 100, 'chromosomes': 22, 'relatedness': 10**400, 'opposing_genotypes': 0}], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': 'match', 'reason': None, 'compared': 1, 'matches': [{'person_id': 'p1', 'confidence': 'strong_similarity', 'shared_sites': 100, 'chromosomes': 22, 'relatedness': True, 'opposing_genotypes': 0}], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': 'match', 'reason': None, 'compared': 1, 'matches': [{'person_id': 'p1', 'confidence': 'strong_similarity', 'shared_sites': 100, 'chromosomes': 22, 'relatedness': float('inf'), 'opposing_genotypes': 0}], 'incomplete': False})",
            "",
            0,
        ),
        (
            "json.dumps({'status': 'match', 'reason': None, 'compared': 1, 'matches': [{'person_id': 'p1', 'confidence': [], 'shared_sites': 100, 'chromosomes': 22, 'relatedness': 0.99, 'opposing_genotypes': 0}], 'incomplete': False})",
            "",
            0,
        ),
        ("'null'", "", 0),
        ("'[]'", "", 0),
        ("'[' * 2000 + ']' * 2000", "", 0),
        ("'not-json'", "", 0),
        ("''", "", 0),
        ("json.dumps({'error': 'malformed'})", "", 0),
        ("json.dumps({'error': [200, 'ok', 'not an error status']})", "", 0),
        ("''", "secret-worker-traceback", 1),
    ],
)
def test_2276_malformed_or_failed_worker_never_returns_200_without_status(
    tmp_path: Path,
    work: Path,
    stdout_expr: str,
    stderr_text: str,
    exit_code: int,
) -> None:
    (work / "sample.vcf").write_text("##fileformat=VCFv4.2\n", encoding="ascii")
    command = _write_worker(
        tmp_path / "stub_worker.py",
        (
            "import json, sys\n"
            "sys.stdin.buffer.read()\n"
            f"sys.stderr.write({stderr_text!r})\n"
            f"sys.stdout.write({stdout_expr})\n"
            f"sys.exit({exit_code})\n"
        ),
    )
    slot = ComparisonSlot(time_limit=60.0, command=command)
    with _serve(tmp_path, [work], browse_roots=[work], comparison_slot=slot) as client:
        root = _browse_root(client, work)
        status, body = client.request(
            "POST",
            "/library/suggest",
            {"root": root, "path": "sample.vcf", "id": str(uuid4())},
        )
        assert status == 503, body
        assert body["error"]["code"] == "comparison_unavailable"
        if stderr_text:
            assert stderr_text not in body["error"]["message"]


def test_2276_worker_accepts_finite_integer_relatedness(
    tmp_path: Path, work: Path
) -> None:
    (work / "sample.vcf").write_text("##fileformat=VCFv4.2\n", encoding="ascii")
    payload = {
        "status": "match",
        "reason": None,
        "compared": 1,
        "matches": [
            {
                "person_id": "p1",
                "confidence": "strong_similarity",
                "shared_sites": 100,
                "chromosomes": 22,
                "relatedness": 1,
                "opposing_genotypes": 0,
            }
        ],
        "incomplete": False,
    }
    command = _write_worker(
        tmp_path / "int_relatedness_worker.py",
        (
            "import json, sys\n"
            "sys.stdin.buffer.read()\n"
            f"print(json.dumps({payload!r}))\n"
        ),
    )
    slot = ComparisonSlot(time_limit=60.0, command=command)
    with _serve(tmp_path, [work], browse_roots=[work], comparison_slot=slot) as client:
        root = _browse_root(client, work)
        status, body = client.request(
            "POST",
            "/library/suggest",
            {"root": root, "path": "sample.vcf", "id": str(uuid4())},
        )
        assert status == 200, body
        SUGGESTION_VALIDATOR.validate(body)
        assert body == payload


def test_2276_worker_request_error_is_propagated(tmp_path: Path, work: Path) -> None:
    (work / "sample.vcf").write_text("##fileformat=VCFv4.2\n", encoding="ascii")
    command = _write_worker(
        tmp_path / "error_worker.py",
        (
            "import json, sys\n"
            "sys.stdin.buffer.read()\n"
            "print(json.dumps({'error': [403, 'path_not_allowed', 'Denied.']}))\n"
        ),
    )
    slot = ComparisonSlot(time_limit=60.0, command=command)
    with _serve(tmp_path, [work], browse_roots=[work], comparison_slot=slot) as client:
        root = _browse_root(client, work)
        status, body = client.request(
            "POST",
            "/library/suggest",
            {"root": root, "path": "sample.vcf", "id": str(uuid4())},
        )
        assert status == 403, body
        assert body == {"error": {"code": "path_not_allowed", "message": "Denied."}}


def test_2276_timeout_returns_valid_status_and_reaps_slot_for_next_request(
    tmp_path: Path, work: Path
) -> None:
    (work / "sample.vcf").write_text("##fileformat=VCFv4.2\n", encoding="ascii")
    block_file = tmp_path / "block"
    block_file.touch()
    command = _write_worker(
        tmp_path / "timeout_worker.py",
        (
            "import json, sys, time\n"
            "from pathlib import Path\n"
            "sys.stdin.buffer.read()\n"
            f"if Path({str(block_file)!r}).exists():\n"
            "    time.sleep(60)\n"
            f"print(json.dumps({_VALID_NO_MATCH!r}))\n"
        ),
    )
    slot = ComparisonSlot(time_limit=0.05, command=command)
    with _serve(tmp_path, [work], browse_roots=[work], comparison_slot=slot) as client:
        root = _browse_root(client, work)
        status, timed_out = client.request(
            "POST",
            "/library/suggest",
            {"root": root, "path": "sample.vcf", "id": str(uuid4())},
        )
        assert status == 200, timed_out
        SUGGESTION_VALIDATOR.validate(timed_out)
        assert timed_out == {
            "status": "insufficient_data",
            "reason": "time_limit",
            "incomplete": True,
            "compared": 0,
            "matches": [],
        }

        block_file.unlink()
        slot.time_limit = 60.0
        status, recovered = client.request(
            "POST",
            "/library/suggest",
            {"root": root, "path": "sample.vcf", "id": str(uuid4())},
        )
        assert status == 200, recovered
        SUGGESTION_VALIDATOR.validate(recovered)
        assert recovered == _VALID_NO_MATCH


def test_2276_busy_and_active_cancel_are_deterministic(
    tmp_path: Path, work: Path
) -> None:
    (work / "sample.vcf").write_text("##fileformat=VCFv4.2\n", encoding="ascii")
    ready_file = tmp_path / "ready"
    block_file = tmp_path / "block"
    block_file.touch()
    command = _write_worker(
        tmp_path / "sync_worker.py",
        (
            "import json, sys, time\n"
            "from pathlib import Path\n"
            "sys.stdin.buffer.read()\n"
            f"if Path({str(block_file)!r}).exists():\n"
            f"    Path({str(ready_file)!r}).write_text('ready', encoding='ascii')\n"
            "    time.sleep(60)\n"
            f"print(json.dumps({_VALID_NO_MATCH!r}))\n"
        ),
    )
    slot = ComparisonSlot(time_limit=60.0, command=command)
    with _serve(tmp_path, [work], browse_roots=[work], comparison_slot=slot) as client:
        root = _browse_root(client, work)
        first_id = str(uuid4())
        outcome: list[tuple[int, Any]] = []

        def run_first() -> None:
            outcome.append(
                client.request(
                    "POST",
                    "/library/suggest",
                    {"root": root, "path": "sample.vcf", "id": first_id},
                )
            )

        thread = threading.Thread(target=run_first, daemon=True)
        thread.start()
        deadline = time.monotonic() + 30.0
        while not ready_file.exists():
            assert time.monotonic() < deadline, "Comparison worker did not start"
            time.sleep(0.01)

        busy_status, busy_body = client.request(
            "POST",
            "/library/suggest",
            {"root": root, "path": "sample.vcf", "id": str(uuid4())},
        )
        assert busy_status == 503, busy_body
        assert busy_body["error"]["code"] == "busy"

        cancel_status, cancel_body = client.request(
            "DELETE", "/library/suggest?" + urlencode({"id": first_id})
        )
        assert cancel_status == 200, cancel_body

        thread.join(timeout=30.0)
        assert not thread.is_alive()
        first_status, first_body = outcome[0]
        assert first_status == 200, first_body
        SUGGESTION_VALIDATOR.validate(first_body)
        assert first_body["status"] == "insufficient_data"
        assert first_body["reason"] == "cancelled"

        block_file.unlink()
        next_status, next_body = client.request(
            "POST",
            "/library/suggest",
            {"root": root, "path": "sample.vcf", "id": str(uuid4())},
        )
        assert next_status == 200, next_body
        SUGGESTION_VALIDATOR.validate(next_body)
        assert next_body == _VALID_NO_MATCH


@pytest.mark.skipif(sys.platform == "win32", reason="RLIMIT_AS is POSIX-only")
def test_2276_worker_inspects_storage_before_applying_rlimit_as(
    tmp_path: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import resource

    events: list[str] = []

    class FakeStorageInspector:
        def __init__(self) -> None:
            events.append("storage")

        def classify(self, path: object) -> None:
            return None

    def fake_setrlimit(kind: int, limits: tuple[int, int]) -> None:
        assert kind == resource.RLIMIT_AS
        events.append("setrlimit")

    monkeypatch.setattr(library_suggest, "StorageInspector", FakeStorageInspector)
    monkeypatch.setattr(resource, "setrlimit", fake_setrlimit)

    (work / "reads.bam").write_bytes(b"synthetic")
    from wgsextract_cli.server.library import _id

    payload = json.dumps(
        {
            "root": _id(work.resolve()),
            "path": "reads.bam",
            "library_roots": [str(work.resolve())],
            "browse_roots": [str(work.resolve())],
            "registry_path": str(tmp_path / "state" / "library.json"),
            "reference": None,
            "panels": [],
        }
    ).encode()
    library_suggest.main(io.BytesIO(payload))
    assert events == ["storage", "setrlimit"]
    report = json.loads(capsys.readouterr().out)
    SUGGESTION_VALIDATOR.validate(report)
    assert report["status"] == "insufficient_data"
    assert report["reason"] == "unsupported_format"
