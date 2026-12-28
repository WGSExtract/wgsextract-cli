"""The offline caller recommendation follows explicit platform flags."""

from wgsextract_cli.api._specs.call_variants import CallSvParams
from wgsextract_cli.server import preflight_callers
from wgsextract_cli.server.path_guard import PathGuard


def test_3161_pacbio_wins_over_long_read(tmp_path, monkeypatch):
    selected = []

    def installed_tool(name, **kwargs):
        selected.append(name)
        return str(tmp_path / name) if name != "sniffles" else None

    monkeypatch.setattr(preflight_callers.dependencies, "get_tool_path", installed_tool)
    monkeypatch.setattr(preflight_callers, "tool_unsupported_reason", lambda tool: None)
    monkeypatch.setattr(preflight_callers, "platform_unavailable_tools", lambda: [])
    issues = preflight_callers.caller_diagnostics(
        CallSvParams(input=tmp_path / "reads.bam", pacbio=True, long_read=True),
        {},
        PathGuard([tmp_path]),
    )
    assert issues == []
    assert "pbsv" in selected
    assert "sniffles" not in selected
