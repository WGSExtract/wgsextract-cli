"""Corrupt Install Lab evidence to verify that its oracles reject bad runs."""

from __future__ import annotations

import json
import plistlib
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from scripts.installlab import app_contract, gui_oracle

# Corruptions of a passing run's evidence, each of which the oracle must catch.
MUTATIONS: dict[str, Callable[[Path], object]] = {
    "wrong-nonce": lambda r: (r / "nonce").write_text("0" * 32, encoding="utf-8"),
    "missing-step": lambda r: (r / "evidence" / "uninstall.rc").unlink(),
    "failed-step": lambda r: (r / "workload" / "evidence" / "snp.rc").write_text(
        "1", encoding="utf-8"
    ),
    "wrong-haplogroup": lambda r: _rewrite(
        r / "workload" / "mt_haplo" / "haplogrep_results.txt", "H16a1", "H1"
    ),
    "missing-output": lambda r: shutil.rmtree(r / "workload" / "align"),
    "empty-calls": lambda r: (
        r / "workload" / "snp" / "HG00096.hg19-mini_snp.vcf.gz"
    ).write_bytes(b""),
    "leftover-state": lambda r: _append(
        r / "inventory-after_uninstall.txt", f"dir\t{_planted(r)['leftover']}"
    ),
    "invisible-install": lambda r: shutil.copy2(
        r / "inventory-baseline.txt", r / "inventory-after_install.txt"
    ),
    "contaminated-baseline": lambda r: _append(
        r / "preexisting-tools.txt", f"samtools\t{_planted(r)['tool']}"
    ),
    "silent-y-failure": lambda r: (
        r / "workload" / "evidence" / "y_haplo.log"
    ).write_text("", encoding="utf-8"),
}


def _json_edit(path: Path, edit: Callable[[Any], None]) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    edit(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def _fail_action(report: Any) -> None:
    action = json.loads(app_contract.plan_path.read_text(encoding="utf-8"))["steps"][0][
        "id"
    ]
    for step in report["steps"]:
        if step.get("id") == action:
            step["status"] = "failed"


def _flip_signature(r: Path, step: str, app: gui_oracle.AppPlatform) -> None:
    """The opposite of what the signature check saw: a local build accepted, or
    a signed release refused (CI tests releases); either must fail the run."""
    signed = json.loads((r / "lab-run.json").read_text(encoding="utf-8"))["signed"]
    (r / "evidence" / f"{step}.rc").write_text("1" if signed else "0", encoding="utf-8")
    text = app.unsigned_text if signed else app.signed_text
    (r / "evidence" / f"{step}.log").write_text(text + "\n", encoding="utf-8")


def _gui_platform(results: Path) -> gui_oracle.AppPlatform:
    return gui_oracle.app_platform(
        json.loads((results / "lab-run.json").read_text(encoding="utf-8"))
    )


def _preferences_left(r: Path, saved: dict[str, object] | None) -> None:
    """The app's preferences file left behind, holding `saved` (None: no copy
    saved). Only an empty one is excused (AppPlatform.emptied_preferences)."""
    _append(
        r / "inventory-after_uninstall.txt",
        f"file\t{_planted(r)['home']}{_gui_platform(r).emptied_preferences}",
    )
    copy = r / "uninstall-preferences.plist"
    copy.unlink(missing_ok=True)
    if saved is not None:
        copy.write_bytes(plistlib.dumps(saved, fmt=plistlib.FMT_BINARY))


# The app reports its own setup, actions and uninstall; corrupting what it
# reports must fail the run as surely as corrupting the outputs.
GUI_MUTATIONS: dict[str, Callable[[Path], object]] = {
    "wrong-nonce": MUTATIONS["wrong-nonce"],
    "missing-step": MUTATIONS["missing-step"],
    "wrong-haplogroup": MUTATIONS["wrong-haplogroup"],
    "missing-output": MUTATIONS["missing-output"],
    "empty-calls": MUTATIONS["empty-calls"],
    "leftover-state": lambda r: _append(
        r / "inventory-after_uninstall.txt",
        f"dir\t{_planted(r)['home']}/Library/Application Support/dev.guiforcli.embed.wgsextract",
    ),
    "invisible-install": MUTATIONS["invisible-install"],
    "contaminated-baseline": MUTATIONS["contaminated-baseline"],
    "setup-failed": lambda r: _json_edit(
        r / "setup-result.json", lambda d: d.update(status="failed")
    ),
    "action-failed": lambda r: _json_edit(r / "bundle-report.json", _fail_action),
    "action-missing": lambda r: _json_edit(
        r / "bundle-report.json", lambda d: d.update(steps=d["steps"][:-1])
    ),
    "uninstall-failed": lambda r: _json_edit(
        r / "uninstall-result.json", lambda d: d.update(status="failed")
    ),
    "signature-flipped": lambda r: _flip_signature(r, "gatekeeper", gui_oracle.MACOS),
    "gatekeeper-off": lambda r: (r / "gatekeeper-status.txt").write_text(
        "assessments disabled\n", encoding="utf-8"
    ),
    "no-window": lambda r: (r / _gui_platform(r).window_file).write_text(
        "", encoding="utf-8"
    ),
    "preferences-kept": lambda r: _preferences_left(r, {"NSWindow Frame main": "x"}),
    "preferences-unsaved": lambda r: _preferences_left(r, None),
    # The #448 race: a later step started while the app was still running setup.
    "step-beside-setup": lambda r: _step_beside_setup(r / "timeline.tsv"),
}
_WIN_HOME = "C:/Users/lab user"
_WIN_COMMON = [
    "wrong-nonce",
    "missing-step",
    "wrong-haplogroup",
    "missing-output",
    "empty-calls",
    "invisible-install",
    "contaminated-baseline",
    "setup-failed",
    "action-failed",
    "action-missing",
    "uninstall-failed",
    "step-beside-setup",
]
# The Windows app: the same, plus what a Windows uninstall can leave behind.
WINDOWS_GUI_MUTATIONS: dict[str, Callable[[Path], object]] = {
    **{name: GUI_MUTATIONS[name] for name in _WIN_COMMON},
    "leftover-state": lambda r: _append(
        r / "inventory-after_uninstall.txt",
        f"dir\t{_WIN_HOME}/AppData/Local/WGSExtract-gui",
    ),
    "apps-entry-left": lambda r: _append(
        r / "inventory-after_uninstall.txt",
        "regkey\tHKEY_CURRENT_USER/Software/Microsoft/Windows/CurrentVersion/Uninstall/WGSExtract",
    ),
    "shortcut-left": lambda r: _append(
        r / "inventory-after_uninstall.txt",
        f"file\t{_WIN_HOME}/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/WGSExtract.lnk",
    ),
    "user-path-left": lambda r: _append(
        r / "inventory-after_uninstall.txt",
        f"reg\tHKCU:/Environment/Path\tExpandString:{_WIN_HOME}/.pixi/bin",
    ),
    "app-still-running": lambda r: _append(
        r / "inventory-after_uninstall.txt",
        f"proc\t{_WIN_HOME}/AppData/Local/Programs/WGSExtract/node/node.exe",
    ),
    "signature-flipped": lambda r: _flip_signature(r, "signature", gui_oracle.WINDOWS),
    "no-window": lambda r: (r / "app-stdout.txt").write_text("", encoding="utf-8"),
}
# The Linux app: the same, plus what removing a package can leave behind.
LINUX_GUI_MUTATIONS: dict[str, Callable[[Path], object]] = {
    **{name: GUI_MUTATIONS[name] for name in _WIN_COMMON},
    "leftover-state": lambda r: _append(
        r / "inventory-after_uninstall.txt",
        "dir\t/home/tester/.local/share/WGSExtract-gui",
    ),
    "pixi-left": lambda r: _append(
        r / "inventory-after_uninstall.txt", "dir\t/home/tester/.pixi"
    ),
    "desktop-entry-left": lambda r: _append(
        r / "inventory-after_uninstall.txt",
        "file\t/usr/share/applications/WGSExtract.desktop",
    ),
    "no-window": lambda r: (r / "app-stdout.txt").write_text("", encoding="utf-8"),
}


def _step_beside_setup(timeline: Path) -> None:
    rows = timeline.read_text(encoding="utf-8").splitlines()
    ms = next(r.split("\t")[0] for r in rows if "\tapp-launched " in r)
    _append(timeline, f"{int(ms) + 1}\tstep-start uninstall")


def _planted(results: Path) -> dict[str, str]:
    """Paths the mutations plant, in the form the run's own machine records."""
    meta = json.loads((results / "lab-run.json").read_text(encoding="utf-8"))
    target = meta["target"]
    if target.startswith("windows"):
        return {
            "home": "C:/Users/lab user",
            "leftover": "C:/Users/lab user/.pixi",
            "tool": "c:/msys64/ucrt64/bin/samtools.exe",
        }
    # host_platform is where lab.py ran; only for `host` is that the machine.
    if target == "macos" or (
        target == "host" and meta.get("host_platform") == "darwin"
    ):
        home = meta.get("home", "/Users/admin")
        return {
            "home": home,
            "leftover": f"{home}/.pixi",
            "tool": "/opt/homebrew/bin/samtools",
        }
    home = meta.get("home", "/home/tester")
    return {
        "home": home,
        "leftover": f"{home}/.pixi",
        "tool": "/usr/local/bin/samtools",
    }


def _rewrite(path: Path, old: str, new: str) -> None:
    path.write_text(
        path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8"
    )


def _append(path: Path, line: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")


def copy_mutation_evidence(source: Path, destination: Path) -> None:
    """Copy the whole results tree for mutation, excluding coordination files."""
    shutil.copytree(
        source,
        destination,
        symlinks=True,
        ignore=shutil.ignore_patterns("*.lock", "*.guard"),
    )


def for_run(meta: Mapping[str, Any]) -> dict[str, Callable[[Path], object]]:
    """Select the mutations for the recorded product and target."""
    if meta.get("product") != "gui":
        return MUTATIONS
    if meta["target"].startswith("windows"):
        return WINDOWS_GUI_MUTATIONS
    if meta["target"] == "linux":
        return LINUX_GUI_MUTATIONS
    return GUI_MUTATIONS
