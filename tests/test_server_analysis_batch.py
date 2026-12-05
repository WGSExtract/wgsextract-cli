"""Batch admission and missing-data cancellation through the real HTTP queue."""

import json
import sys
from pathlib import Path
from uuid import uuid4

from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam
from tests.server_helpers import Client, _serve
from tests.sex_fixtures import distributed_alignment
from wgsextract_cli.core.config import get_config_path, scoped_config
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.job_history import JobHistoryPolicy

_WORKER = """
import json, sys
from pathlib import Path
request = json.loads(sys.stdin.readline())
source = Path(request["params"]["input"])
if source.stem == "blocker":
    sys.stdin.readline()
    result = {"status": "cancelled", "exit_code": 130}
elif source.stem == "first":
    result = {"status": "failed", "exit_code": 2, "error": {
        "kind": "usage", "code": "public_data_missing", "message": "Fixture asset unavailable."
    }}
else:
    result = {"status": "ok", "exit_code": 0}
print(json.dumps({"event": "result", "result": result}), flush=True)
"""


def test_2110_analysis_batch_waits_in_server_queue_and_cancels_only_its_pending_peers(
    tmp_path: Path,
) -> None:
    def params(name: str) -> dict[str, str]:
        path = tmp_path / f"{name}.bam"
        path.touch()
        return {"input": str(path), "outdir": str(tmp_path / name)}

    with _serve(
        tmp_path, [tmp_path], worker_command=[sys.executable, "-c", _WORKER]
    ) as client:
        _, blocker = client.request("POST", "/ops/microarray", params("blocker"))
        assert blocker["status"] == "running"
        members = [
            {
                "id": str(uuid4()),
                "params": {**params(name), "network": "full", "download": True},
            }
            for name in ("first", "second", "third")
        ]
        status, response = client.request(
            "POST", "/jobs/analysis-batch", {"op": "microarray", "jobs": members}
        )
        ids = [member["id"] for member in members]
        assert status == 202 and response["ids"] == ids
        _, unrelated = client.request("POST", "/ops/microarray", params("unrelated"))
        assert unrelated["status"] == "queued"

        # A fresh client (like a reloaded page) sees every admitted job while
        # the previous worker still owns the only analysis slot.
        reloaded = Client(client.url.removesuffix("/v1"))
        for job_id in ids:
            status, queued = reloaded.request("GET", f"/jobs/{job_id}?full=1")
            assert status == 200 and queued["status"] == "queued"
            assert (
                queued["params"]["network"] == "off"
                and not queued["params"]["download"]
            )
            assert (tmp_path / "state" / "jobs" / f"{job_id}.json").exists()

        assert reloaded.request("DELETE", f"/jobs/{blocker['id']}")[0] == 202
        _, first = reloaded.request("GET", f"/jobs/{ids[0]}?wait=10")
        assert first["status"] == "failed"
        assert first["error"]["code"] == "public_data_missing"
        for job_id in ids[1:]:
            _, stopped = reloaded.request("GET", f"/jobs/{job_id}?wait=10")
            assert stopped["status"] == "cancelled"
            assert "started" not in stopped
            assert stopped["error"]["code"] == first["error"]["code"]
            assert first["error"]["message"] in stopped["error"]["message"]
        _, other = reloaded.request("GET", f"/jobs/{unrelated['id']}?wait=10")
        assert other["status"] == "succeeded"

    # Keep batch receipts addressable even when a restarted server prunes
    # standalone jobs that did not publish an output.
    with _serve(tmp_path, [tmp_path], history_policy=JobHistoryPolicy(0, 0)) as client:
        for job_id, expected in zip(
            ids, ("failed", "cancelled", "cancelled"), strict=True
        ):
            status, member = client.request("GET", f"/jobs/{job_id}")
            assert status == 200 and member["status"] == expected
            assert member["error"]["code"] == "public_data_missing"
        assert client.request("GET", f"/jobs/{unrelated['id']}")[0] == 404


def test_2110_analysis_batch_validates_all_input_paths_before_admission(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    with _serve(tmp_path, [allowed]) as client:
        ids = [str(uuid4()), str(uuid4())]
        status, error = client.request(
            "POST",
            "/jobs/analysis-batch",
            {
                "op": "lineage/y-haplogroup",
                "jobs": [
                    {"id": ids[0], "params": {"input": str(allowed / "reads.bam")}},
                    {"id": ids[1], "params": {"input": str(tmp_path / "outside.bam")}},
                ],
            },
        )
        assert status == 403 and error["error"]["code"] == "path_not_allowed"
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_tools("samtools")
def test_2128_blocked_y_batch_leaves_no_receipts_and_can_retry(
    tmp_path: Path,
) -> None:
    eligible = distributed_alignment(tmp_path / "eligible.bam", x_depth=4, y_depth=4)
    blocked = distributed_alignment(tmp_path / "blocked.bam", x_depth=4, y_depth=0)
    first, second = str(uuid4()), str(uuid4())
    blocked_params: dict[str, object] = {"input": str(blocked)}
    members = [
        {"id": first, "params": {"input": str(eligible)}},
        {"id": second, "params": blocked_params},
    ]
    request = {"op": "lineage/y-haplogroup", "jobs": members}
    with _serve(tmp_path, [tmp_path]) as client:
        status, refused = client.request("POST", "/jobs/analysis-batch", request)
        assert (status, refused["error"]["code"]) == (400, "no_y_chromosome")
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert client.request("GET", f"/jobs/{first}")[0] == 404

        blocked_params["force"] = True
        status, admitted = client.request("POST", "/jobs/analysis-batch", request)
        assert status == 202 and admitted["ids"] == [first, second]


@needs_htslib
def test_2110_missing_yleaf_data_survives_worker_transport_as_a_stable_code(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    config = get_config_path()
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    bam = tmp_path / "reads.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "read\t0\tchrY\t20\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        bam,
    )
    run_command(["samtools", "index", bam])
    with scoped_config(config), _serve(tmp_path, [tmp_path]) as client:
        status, job = client.request(
            "POST",
            "/ops/lineage/y-haplogroup?wait=15",
            {"input": str(bam), "network": "off", "download": False},
        )
        assert status == 200 and job["status"] == "failed", job
        assert job["error"]["code"] == "public_data_missing"
        assert job["error"]["kind"] == "usage"
