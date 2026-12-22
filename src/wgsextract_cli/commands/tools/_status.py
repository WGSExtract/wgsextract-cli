import logging
import platform
import sys
from typing import Any

from wgsextract_cli.api._specs.tools import (
    ToolsCheckParams,
    ToolsInstallParams,
    ToolsListParams,
    ToolsRemoveParams,
)
from wgsextract_cli.commands._command_needs import tool_users
from wgsextract_cli.core import optional_tools
from wgsextract_cli.core.dependency_checks import (
    UNKNOWN_TOOL_VERSION,
    check_all_dependencies,
)
from wgsextract_cli.core.issue_report.environment import host_details
from wgsextract_cli.core.native_support import require_native_tool
from wgsextract_cli.core.pixi_tools import batch_locked_queries, pixi_install_command
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.tool_catalog import platform_unavailable_tools
from wgsextract_cli.core.utils import MissingDependencyError
from wgsextract_cli.core.windows_app_control import is_blocked_probe


def _stdout_can_encode(*values: str) -> bool:
    encoding = getattr(sys.stdout, "encoding", None)
    if not encoding:
        return True
    try:
        for value in values:
            value.encode(encoding)
    except UnicodeEncodeError:
        return False
    return True


def _status_text(path: object, *, optional: bool = False, alt_env: bool = False) -> str:
    present = bool(path)
    if _stdout_can_encode("✅", "❌", "⚠️", "🔵"):
        if present and alt_env:
            return "🔵"
        if present:
            return "✅"
        return "⚠️ " if optional else "❌"
    if present and alt_env:
        return "ALT"
    if present:
        return "OK"
    return "WARN" if optional else "MISS"


def _tool_source(tool: dict[str, Any]) -> str:
    if is_blocked_probe(tool["version"]):
        return " [blocked]"
    alt_env = tool.get("alt_env")
    if alt_env:
        return f" [pixi alt env: {alt_env}]"
    return f" [{tool['runtime']}]" if tool.get("runtime") else ""


def _row(tool: dict[str, Any]) -> dict[str, Any]:
    return {
        key: tool.get(key) for key in ("name", "path", "runtime", "version", "alt_env")
    }


def run(params: ToolsCheckParams, *, debug: bool = False) -> None:
    """``tools check``. ``debug`` (the CLI's --debug) logs one tool's path
    instead of printing it."""
    result = current_result()
    if params.tool:
        require_native_tool(params.tool)
        from wgsextract_cli.core.dependencies import get_tool_path

        path = get_tool_path(params.tool)
        result.set_details({"tool": params.tool, "path": path})
        if path:
            if not debug:
                human_output(path)
            else:
                logging.debug(f"Found {params.tool} at {path}")
            return
        else:
            if reason := optional_tools.unavailable_reason(params.tool):
                raise MissingDependencyError(reason)
            command = pixi_install_command(params.tool)
            hint = f". Run: {command}" if command else ""
            raise MissingDependencyError(f"Tool not found: {params.tool}{hint}")

    results = _report()
    missing, blocked = [], []
    for tool in results["mandatory"]:
        if is_blocked_probe(tool["version"]):
            blocked.append(tool["version"].removeprefix("Error: "))
        elif not tool["path"]:
            missing.append(tool["name"])
    messages = []
    if missing:
        messages.append(
            f"Missing mandatory tool(s): {', '.join(missing)}. "
            "Install them to ensure full functionality."
        )
    if messages or blocked:
        raise MissingDependencyError(" ".join(messages + blocked))
    logging.info("All mandatory tools verified successfully.")


def run_list(params: ToolsListParams) -> None:
    """``tools list``: the report ``tools check`` prints, without failing when a
    mandatory tool is missing."""
    _report()


def run_install(params: ToolsInstallParams) -> None:
    """``tools install``."""
    details = optional_tools.install(params.tool, accept_license=params.accept_license)
    current_result().set_details(details)
    human_output(f"Installed {params.tool} ({details['path']}).")
    if license := details.get("license"):
        human_output(
            f"{params.tool} is licensed under the {license['name']}: "
            f"{license['terms']} ({license['url']})."
        )


def run_uninstall(params: ToolsRemoveParams) -> None:
    """``tools remove``."""
    details = optional_tools.uninstall(params.tool)
    current_result().set_details(details)
    if details["environment"] == "jartools":
        removed = details.get("jar_path") or details["path"]
        human_output(f"Removed {params.tool} ({removed}).")
        return
    human_output(
        f"Removed the Pixi environment '{details['environment']}' "
        f"({', '.join(details['tools'])})."
    )


def _report() -> dict[str, list[dict[str, Any]]]:
    """Checks every tool, prints the table and sets the result's details:
    ``mandatory`` and ``optional`` rows, ``unavailable_on_platform`` and
    ``tools``, every tool with its status and what can be done about it."""
    logging.info("Verifying bioinformatics tool installations...")
    with batch_locked_queries():
        results = check_all_dependencies()
        unavailable = platform_unavailable_tools()
        tools = [
            optional_tools.tool_row(_row(tool), group)
            for group in ("mandatory", "optional")
            for tool in results[group]
        ] + [optional_tools.unavailable_row(tool) for tool in unavailable]
    users = tool_users()
    for row in tools:
        row["used_by"] = users.get(str(row["name"]), [])
    current_result().set_details(
        {group: [_row(tool) for tool in results[group]] for group in results}
        | {"unavailable_on_platform": unavailable, "tools": tools}
        | {"host": host_details()}
    )

    human_output("\nMandatory Tools:")
    human_output("-" * 60)
    for tool in results["mandatory"]:
        status = _status_text(tool["path"], alt_env=bool(tool.get("alt_env")))
        source = _tool_source(tool)
        version = (
            f" ({tool['version']})"
            if tool["version"] and tool["version"] != UNKNOWN_TOOL_VERSION
            else ""
        )
        human_output(f"{status} {tool['name']:<20} {source}{version}")

    human_output("\nOptional Tools:")
    human_output("-" * 60)
    for tool in results["optional"]:
        status = _status_text(
            tool["path"], optional=True, alt_env=bool(tool.get("alt_env"))
        )
        source = _tool_source(tool)
        version = (
            f" ({tool['version']})"
            if tool["version"] and tool["version"] != UNKNOWN_TOOL_VERSION
            else ""
        )
        human_output(f"{status} {tool['name']:<20} {source}{version}")

    if unavailable:
        host = f"{sys.platform} {platform.machine()}"
        human_output(f"\nNot available on {host}: {', '.join(unavailable)}")

    human_output("\n" + "=" * 60)
    return results
