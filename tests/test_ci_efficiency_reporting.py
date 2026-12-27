"""Weekly record gaps and receipt-attributable selector figures (#2842)."""

import io
import json
import re
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_efficiency_report as efficiency
from scripts.ci_github import GitHub, read_many

CI_POLICY = True
START = efficiency.stamp("2026-12-14T00:00:00Z")
END = efficiency.stamp("2026-12-21T00:00:00Z")


def comment(
    first: str, last: str, *, login: str = "github-actions[bot]"
) -> efficiency.Row:
    return {
        "user": {"login": login},
        "body": f"(AI): **Weekly CI efficiency: {first} to {last} UTC (end exclusive)**",
    }


def test_weekly_record_status_reports_gap_and_overdue_rule(tmp_path: Path) -> None:
    comments = [
        comment("2026-11-23", "2026-11-30"),
        comment("2026-12-07", "2026-12-14"),
        comment("2026-11-30", "2026-12-07", login="untrusted"),
    ]
    ledger = tmp_path / "ledger.md"
    ledger.write_text("| Review rule | date | risk | cost | Keep | 2026-12-10 |\n")
    body = efficiency.report(
        [],
        [],
        START,
        END,
        coverage=efficiency.weekly_record_status(comments, START),
        overdue_rules=efficiency.overdue_process_rules(ledger, date(2026, 12, 21)),
    )
    assert "Missing weekly records: 1" in body
    assert "2026-W49 (2026-11-30 to 2026-12-07)" in body
    assert "2026-12-10`: Review rule" in body
    assert "Token data missing" in body


def test_weekly_record_status_complete_weeks_and_token_receipt() -> None:
    comments = [
        comment("2026-11-23", "2026-11-30"),
        comment("2026-11-30", "2026-12-07"),
        comment("2026-12-07", "2026-12-14"),
        comment("2026-12-14", "2026-12-21"),
    ]
    comments[-1]["body"] += "\n- Token/AIU evidence: https://example.org/weekly-51"
    body = "\n".join(efficiency.weekly_record_status(comments, START))
    assert "Missing weekly records: 0" in body
    assert "Token data missing" not in body
    assert "https://example.org/weekly-51" in body


@pytest.mark.parametrize(
    "comments",
    [
        [],
        [comment("2026-99-99", "2026-12-14")],
        [comment("2026-12-01", "2026-12-08")],
        [comment("2026-12-07", "2026-12-21")],
    ],
)
def test_weekly_record_status_does_not_invent_baseline(
    comments: list[efficiency.Row],
) -> None:
    assert "history unavailable" in "\n".join(
        efficiency.weekly_record_status(comments, START)
    )


def observation(
    confirmed: int, observed: int, state: str = "measured"
) -> efficiency.Row:
    return {
        "repository": "owner/repo",
        "run": {"id": 7, "created_at": "2026-12-15T00:00:00Z"},
        "artifact": 19,
        "payload": {
            "misses": [
                {"test": f"tests/test_{n}.py", "pr_run": 100 + n}
                for n in range(confirmed)
            ],
            "escape_rate": {"observed_failures": observed, "attribution": state},
        },
    }


@pytest.mark.parametrize(
    ("confirmed", "observed", "state", "expected"),
    [
        (0, 3, "measured", "| 0 | 3 | at least 0.00% | partial:"),
        (1, 3, "partial", "| 1 | 3 | at least 33.33% | partial:"),
        (1, 1, "measured", "| 1 | 1 | 100.00% | measured:"),
        (0, 3, "unavailable", "| 0 | 3 | unavailable | attribution unavailable"),
        (0, 0, "measured", "| 0 | 0 | unavailable | no failing-file denominator"),
    ],
)
def test_selector_escape_figures_distinguishes_evidence_states(
    confirmed: int,
    observed: int,
    state: str,
    expected: str,
) -> None:
    body = "\n".join(
        efficiency.selector_escape_figures(
            [observation(confirmed, observed, state)], START, END
        )
    )
    assert expected in body
    assert "2026-12-14 to 2026-12-21 UTC" in body
    assert "/actions/runs/7/artifacts/19" in body
    assert "not confirmed escapes" in body
    assert "215 historical" in body
    if confirmed:
        assert "/actions/runs/100" in body


def test_selector_escape_figures_missing_reports_are_not_zero() -> None:
    row = observation(0, 0)
    del row["payload"]
    body = "\n".join(efficiency.selector_escape_figures([row], START, END))
    assert "| unknown | unknown | unavailable |" in body
    assert "| 0 | 0 |" not in body
    assert "No scheduled Ubuntu runs found" in "\n".join(
        efficiency.selector_escape_figures([], START, END)
    )


def test_collect_selector_observations_reads_report_and_keeps_missing_nightly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Reports(GitHub):
        def pages(
            self, path: str, key: str | None = None, *, max_pages: int = 100
        ) -> list[efficiency.Row]:
            if path.startswith("actions/workflows/"):
                assert "event=schedule" in path
                return [
                    {"id": n, "created_at": f"2026-12-{day}T00:00:00Z"}
                    for n, day in [(1, 14), (2, 15), (3, 21)]
                ]
            if "runs/1/" in path:
                return [
                    {
                        "id": 19,
                        "name": "linux-selector-misses",
                        "expired": False,
                        "size_in_bytes": 200,
                    }
                ]
            return []

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("report.json", json.dumps(observation(0, 3)["payload"]))

    def download(path: str, **kwargs: object) -> bytes:
        assert path == "repos/owner/repo/actions/artifacts/19/zip"
        return archive.getvalue()

    monkeypatch.setattr(efficiency, "gh_api_bytes", download)
    rows = efficiency.collect_selector_observations(Reports("owner/repo"), START, END)
    assert len(rows) == 2
    assert rows[0]["payload"]["escape_rate"]["observed_failures"] == 3
    assert "payload" not in rows[1]
    assert "missing or expired" in rows[1]["reason"]


def test_selector_escape_figures_keeps_receipt_links_outside_nightly_table() -> None:
    rows = [observation(1, 1), observation(1, 2)]
    body = "\n".join(efficiency.selector_escape_figures(rows, START, END))
    last_row = body.index("| 1 | 2 | at least 50.00% |")
    assert body.index("Selector coverage [PR selection receipt") > last_row
    assert body.count("Selector coverage [PR selection receipt 100]") == 1


# Recorded from this repository's PRs 551 and 2788; 2944 has no events here.
TIMELINES: dict[int, list[efficiency.Row]] = {
    551: [
        {
            "__typename": "HeadRefForcePushedEvent",
            "createdAt": "2026-11-08T05:49:47Z",
            "afterCommit": {"oid": "f9d532cc811d6fb9456ecc58d56bc7e36707c1a9"},
        },
        {
            "__typename": "HeadRefForcePushedEvent",
            "createdAt": "2026-11-08T06:57:29Z",
            "afterCommit": {"oid": "05a2c14457cc35858e1c29d5d77df9e32b298f91"},
        },
    ],
    2788: [
        {"__typename": "ReadyForReviewEvent", "createdAt": "2026-12-17T05:17:13Z"},
        {"__typename": "ConvertToDraftEvent", "createdAt": "2026-12-17T05:38:40Z"},
        {"__typename": "ReadyForReviewEvent", "createdAt": "2026-12-17T06:43:48Z"},
        {
            "__typename": "RemovedFromMergeQueueEvent",
            "createdAt": "2026-12-17T07:13:33Z",
            "reason": "merged",
        },
    ],
    2944: [],
}


class RecordedTimelines(GitHub):
    """Serve the recorded events, `page_size` per PR and query."""

    def __init__(self, page_size: int) -> None:
        super().__init__("owner/repo")
        self.page_size = page_size
        self.queries: list[list[int]] = []

    def request(
        self, method: str, path: str, data: efficiency.Row | None = None
    ) -> Any:
        assert (method, path) == ("POST", "graphql") and data is not None
        numbers = [
            int(n) for n in re.findall(r"pullRequest\(number: (\d+)", data["query"])
        ]
        self.queries.append(numbers)
        cursor = re.search(r'after:"(\d+)"', data["query"])
        start = int(cursor[1]) if cursor else 0
        stop = start + self.page_size
        nodes = {
            f"n{number}": {
                "timelineItems": {
                    "nodes": TIMELINES[number][start:stop],
                    "pageInfo": {
                        "hasNextPage": len(TIMELINES[number]) > stop,
                        "endCursor": str(stop),
                    },
                }
            }
            for number in numbers
            if number in TIMELINES
        }
        errors = [f"no PR {n}" for n in numbers if n not in TIMELINES]
        return {"data": {"repository": nodes}, **({"errors": errors} if errors else {})}


@pytest.mark.parametrize(
    ("page_size", "queries"),
    [
        (100, [[551, 2788, 2944]]),
        # Only the PRs with more events than a page are read again.
        (2, [[551, 2788, 2944], [2788]]),
        (1, [[551, 2788, 2944], [551], [2788], [2788], [2788]]),
    ],
)
def test_3112_timelines_are_batched_without_losing_events(
    page_size: int, queries: list[list[int]]
) -> None:
    api = RecordedTimelines(page_size)
    assert efficiency.timelines(api, [2944, 2788, 551]) == TIMELINES
    assert api.queries == queries


def test_3112_batched_read_splits_large_requests_and_refuses_gaps() -> None:
    api = RecordedTimelines(100)

    def read(query: str) -> Any:
        return api.request("POST", "graphql", {"query": query})

    selection = "timelineItems(first: 100) { nodes { __typename } }"
    found = read_many(read, "owner/repo", "pullRequest", TIMELINES, selection, size=2)
    assert list(found) == [551, 2788, 2944]
    assert api.queries == [[551, 2788], [2944]]
    with pytest.raises(RuntimeError, match="no PR 7"):
        read_many(read, "owner/repo", "pullRequest", [7, 551], selection)
    with pytest.raises(RuntimeError, match="did not return pullRequest #551"):
        read_many(
            lambda query: {"data": {"repository": {"n551": None}}},
            "owner/repo",
            "pullRequest",
            [551],
            selection,
        )
