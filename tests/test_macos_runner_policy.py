import re
from pathlib import Path

import yaml

CI_POLICY = True

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_arm64_macos_runners_pin_single_macos_26_image() -> None:
    allowed = {"macos-26", "macos-15-intel"}
    bad: list[str] = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        workflow = yaml.safe_load(text)
        triggers = workflow.get(True, workflow.get("on"))
        dispatch = (
            (triggers.get("workflow_dispatch"), triggers.get("workflow_call"))
            if isinstance(triggers, dict)
            else ()
        )
        fields: list[object] = [*dispatch]
        for job in (workflow.get("jobs") or {}).values():
            fields.extend(
                (
                    job.get("runs-on"),
                    (job.get("strategy") or {}).get("matrix"),
                    job.get("with"),
                )
            )
        labels = set(re.findall(r"\bmacos-(?:latest|\d+(?:-[\w-]+)?)\b", str(fields)))
        unexpected = sorted(labels - allowed)
        if unexpected:
            bad.append(f"{path.name}: {unexpected}")
        non_comment = "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        if "macos-latest" in non_comment:
            bad.append(f"{path.name}: references macos-latest")
    assert not bad, f"Unexpected macOS runner labels: {bad}"
    aligners = (WORKFLOWS / "macos_aligners.yml").read_text(encoding="utf-8")
    assert (
        "otool -l" in aligners
        and "LC_BUILD_VERSION" in aligners
        and "(13, 0, 0)" in aligners
    )
