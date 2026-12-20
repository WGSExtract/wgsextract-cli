"""GitHub releases-list fixture shared by both installer regressions."""


def releases_list() -> list[dict[str, object]]:
    def release(tag: str, date: str, **extra: object) -> dict[str, object]:
        return {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "published_at": date,
            **extra,
        }

    return [
        release("reference-bootstrap-v1.0.3", "2026-12-17T00:00:00Z"),
        release("v9.0.0", "2026-12-16T00:00:00Z", draft=True),
        release("v8.0.0", "2026-12-15T00:00:00Z", prerelease=True),
        release("v7.0.0-rc.1", "2026-12-14T00:00:00Z"),
        release("v6.0.0", "2026-12-13T00:00:00Z", published_at=None),
        release("v5.0.0", "2026-12-13T00:00:00Z", draft="False"),
        release("v4.0.0", "2026-12-17T00:00:00Z", tag_name=["v4.0.0", "other"]),
        release("v3.0.0", "2026-12-17T00:00:00Z", published_at="not-a-date"),
        release(
            "v2.0.0", "2026-12-17T00:00:00Z", published_at=["2026-12-17T00:00:00Z"]
        ),
        release("v0.17.1", "2026-12-10T00:00:00Z"),
        release(
            "v0.18.0",
            "2026-12-12T00:00:00Z",
            body='Braces { and escaped quotes "tag_name": "v99.0.0"',
            assets=[{"tag_name": "v99.0.0", "draft": False}],
        ),
    ]
