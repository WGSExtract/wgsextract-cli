# tests/test_ancestry_reference_build.py
def test_bucket_listing_gives_up_on_a_stalled_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.ancestry_reference import build

    def stalled(url: str, timeout: float | None = None) -> io.BytesIO:
        assert timeout, "the listing request would wait forever"
        raise TimeoutError("timed out")

    monkeypatch.setattr(build.urllib.request, "urlopen", stalled)
    with pytest.raises(TimeoutError):
        build._list("prefix/")
