"""Static module import graph and selection context for test selection."""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from sys import intern
from typing import NamedTuple

from scripts._ci_select_ast import _runtime_nodes
from scripts._ci_select_cli_groups import _verify_imported_wrapper_calls
from scripts._ci_select_constants import (
    CHILD_COMMAND,
    CLI_BOUNDARY,
    CLI_HELPERS,
    CLI_MAIN,
    CLI_PARSER,
    COMMAND_REGISTRY,
    IN_PROCESS_CLI,
    VCF_CLI_HELPERS,
    FileScan,
)
from scripts._ci_select_scan import _scan_files, scan_module
from scripts._ci_select_verifiers import _is_verified_child_command

# String-valued module attributes that cannot reach a re-exported binding.
_INERT_MODULE_DUNDERS = frozenset({"__doc__", "__file__", "__name__", "__package__"})


class ModuleText(NamedTuple):
    """Imported names and string literals of one module."""

    statements: tuple[str, ...]
    strings: tuple[str, ...]


class ImportGraph:
    """Module edges include package initializers and literal lazy registries."""

    def __init__(
        self,
        root: Path,
        *,
        files: dict[str, Path] | None = None,
        parse: Callable[[Path], ast.Module] | None = None,
    ) -> None:
        self.root = root
        self.files = self.checkout_files(root) if files is None else files
        self.edges: dict[str, set[str]] = {}
        self.import_edges: dict[str, set[str]] = {}
        self.edges_no_registry: dict[str, set[str]] = {}
        self.import_edges_no_registry: dict[str, set[str]] = {}
        self.fixture_cache: dict[tuple[Path, bool], set[str]] = {}
        self.reach_cache: dict[tuple[str, bool], frozenset[str]] = {}
        self.unsafe: set[str] = set()
        self.scans: dict[str, FileScan | None] = {}
        self.lazy_exports: dict[str, dict[str, str]] = {}
        self.lazy_defined: dict[str, set[str]] = {}
        self.lazy_bindings: dict[str, dict[str, set[str]]] = {}
        self.registry_map: dict[str, str] = {}
        self.module_cli_groups: dict[str, frozenset[str] | None] = {}
        self.extra_cli_callers: set[str] = set()
        self._parse_fn = parse
        if parse is None:
            self.scans = _scan_files(self.files)
        else:
            for name, file in self.files.items():
                try:
                    self.scans[name] = scan_module(
                        name, file.name == "__init__.py", parse(file)
                    )
                except (SyntaxError, ValueError, OSError):
                    self.scans[name] = None
        for name, scan in self.scans.items():
            if scan is not None and (table := scan.get("lazy_exports")):
                self.lazy_exports[name] = table
                self.lazy_defined[name] = set(scan.get("lazy_defined") or ())
        self._resolve_lazy_bindings()
        for name, file in self.files.items():
            scan = self.scans[name]
            if scan is None:
                self.edges[name] = set()
                self.import_edges[name] = set()
                self.unsafe.add(name)
                continue
            imports, references = self.resolve(name, file, scan)
            self.import_edges[name] = imports
            self.edges[name] = imports | references
        self._init_lazy_cli_dispatch()
        # Raw scans outweigh the resolved graph, and every process that selects
        # tests keeps its graphs: retain only what move analysis reads (#2977).
        self.module_text: dict[str, ModuleText | None] = {
            name: None
            if scan is None
            else ModuleText(
                tuple(
                    intern(value) for kind, value in scan["ops"] if kind == "statement"
                ),
                tuple(map(intern, scan["strings"])),
            )
            for name, scan in self.scans.items()
        }
        self.scans = {}

    def _init_lazy_cli_dispatch(self) -> None:
        """Prepare command-scoped registry edges when all CLI entrypoints verify lazy."""
        self.lazy_cli_verified = (
            bool(self.registry_map)
            and COMMAND_REGISTRY not in self.unsafe
            and (
                CLI_PARSER not in self.files
                or (
                    (ps := self.scans.get(CLI_PARSER)) is not None
                    and ps.get("lazy_cli_entrypoint") == "parser"
                )
            )
            and (
                CLI_MAIN not in self.files
                or (
                    (ms := self.scans.get(CLI_MAIN)) is not None
                    and ms.get("lazy_cli_entrypoint") == "main"
                )
            )
            and (
                CLI_HELPERS not in self.files
                or (
                    (hs := self.scans.get(CLI_HELPERS)) is not None
                    and hs.get("lazy_cli_entrypoint") == "cli_helpers"
                )
            )
            and (
                IN_PROCESS_CLI not in self.files
                or (
                    (ips := self.scans.get(IN_PROCESS_CLI)) is not None
                    and ips.get("lazy_cli_entrypoint") == "in_process_cli"
                )
            )
            and (
                VCF_CLI_HELPERS not in self.files
                or (
                    (vcs := self.scans.get(VCF_CLI_HELPERS)) is not None
                    and vcs.get("lazy_cli_entrypoint") == "vcf_cli_helpers"
                )
            )
            and self._child_command_verified()
        )
        if not self.lazy_cli_verified:
            self.edges_no_registry = self.edges
            self.import_edges_no_registry = self.import_edges
            return
        reg_targets = set(self.registry_map.values())
        self.edges_no_registry = {
            mod: (es - reg_targets if mod == COMMAND_REGISTRY else es)
            for mod, es in self.edges.items()
        }
        self.import_edges_no_registry = {
            mod: (es - reg_targets if mod == COMMAND_REGISTRY else es)
            for mod, es in self.import_edges.items()
        }
        # Track any symbol imported/accessed from another module so local CLI
        # wrappers are verified at every cross-module call site (fail closed on
        # star imports, escaped module bindings, or unverified external calls).
        external_uses: dict[str, dict[str, set[str] | None]] = {}
        for other_mod, scan in self.scans.items():
            if scan is None:
                continue
            for kind, value in scan["ops"]:
                if kind == "from_attr":
                    prefix, attr = value
                    canon = self._canonical_name(prefix)
                    if canon == other_mod:
                        continue
                    mod_map = external_uses.setdefault(canon, {})
                    if attr == "*":
                        mod_map[other_mod] = None
                    else:
                        bucket = mod_map.setdefault(other_mod, set())
                        if bucket is not None:
                            bucket.add(attr)
                elif kind == "bound_module":
                    target_mod, attrs = value
                    canon = self._canonical_name(target_mod)
                    if canon == other_mod:
                        continue
                    mod_map = external_uses.setdefault(canon, {})
                    if attrs is None:
                        mod_map[other_mod] = None
                    else:
                        bucket = mod_map.setdefault(other_mod, set())
                        if bucket is not None:
                            bucket.update(attrs)
        known_cmds = set(self.registry_map)
        reexport_scans = self._boundary_reexport_scans(external_uses)
        for mod, scan in self.scans.items():
            if mod in CLI_BOUNDARY:
                continue
            if mod in reexport_scans:
                # Calls through a re-exported boundary name make mod a CLI caller.
                self.extra_cli_callers.add(mod)
                scan = reexport_scans[mod]
            if scan is None or scan.get("cli_groups") is None:
                self.module_cli_groups[mod] = None
                continue
            # Ironclad invariant (#1): EVERY resolved edge to CLI_BOUNDARY must
            # have a matching verified boundary proof from _scan_cli_groups;
            # any unrecognized boundary edge (e.g. aliased import_module) MUST
            # fail closed to ALL groups (None), never zero!
            actual_boundaries = self.edges_no_registry.get(mod, set()) & CLI_BOUNDARY
            verified_boundaries = set(scan.get("verified_cli_boundaries") or ())
            if (
                actual_boundaries - verified_boundaries
                # The rest are importlib.resources anchors, which must exist.
                or verified_boundaries - CLI_BOUNDARY - self.files.keys()
            ):
                self.module_cli_groups[mod] = None
                continue
            # If any ancestor conftest.py overrides pytest's `monkeypatch` fixture
            # (or failed to parse), fail closed on any module using verified
            # _vcf_cli_helpers (which may have narrowed install_cached_build_parser).
            if VCF_CLI_HELPERS in verified_boundaries:
                mod_file = self.files.get(mod)
                if mod_file is not None:
                    conftest_overridden = False
                    for parent in (mod_file.parent, *mod_file.parent.parents):
                        conftest = parent / "conftest.py"
                        if conftest.is_file():
                            cname = ".".join(
                                conftest.relative_to(self.root).with_suffix("").parts
                            )
                            cscan = self.scans.get(cname)
                            if cscan is None or cscan.get(
                                "overrides_monkeypatch_fixture"
                            ):
                                conftest_overridden = True
                                break
                        if parent == self.root:
                            break
                    if conftest_overridden:
                        self.module_cli_groups[mod] = None
                        continue
            raw_groups = scan["cli_groups"]
            if all(cmd in known_cmds for cmd in raw_groups):
                self.module_cli_groups[mod] = frozenset(raw_groups)
            else:
                self.module_cli_groups[mod] = None
        # Verify cross-module imports of any local CLI wrappers.
        for mod, scan in self.scans.items():
            scan = reexport_scans.get(mod, scan)
            if mod in CLI_BOUNDARY or scan is None:
                continue
            wrappers: dict[str, str] = scan.get("local_cli_wrappers") or {}
            if not wrappers or self.module_cli_groups.get(mod) is None:
                continue
            importers = external_uses.get(mod, {})
            for other_mod, attrs in importers.items():
                if attrs is None:
                    # Star import or escaped module binding: fail both closed.
                    self.module_cli_groups[mod] = None
                    self.module_cli_groups[other_mod] = None
                    self.extra_cli_callers.add(other_mod)
                    break
                if any(a.startswith("__") for a in attrs):
                    # Reflective/dunder access (e.g. b.__dict__["_run"]("vcf")) fails closed even with no direct wrapper call.
                    self.module_cli_groups[other_mod] = None
                    self.extra_cli_callers.add(other_mod)
                    continue
                used = {w: wrappers[w] for w in attrs if w in wrappers}
                if not used:
                    continue
                self.extra_cli_callers.add(other_mod)
                if self.module_cli_groups.get(other_mod) is None:
                    continue
                try:
                    file_path = self.files[other_mod]
                    other_tree = (
                        self._parse_fn(file_path)
                        if self._parse_fn is not None
                        else ast.parse(file_path.read_text(encoding="utf-8"))
                    )
                except (SyntaxError, ValueError, OSError):
                    self.module_cli_groups[other_mod] = None
                    continue
                extra = _verify_imported_wrapper_calls(
                    other_tree,
                    other_mod,
                    file_path.name == "__init__.py",
                    mod,
                    used,
                )
                if extra is None or not all(cmd in known_cmds for cmd in extra):
                    self.module_cli_groups[other_mod] = None
                else:
                    existing = self.module_cli_groups[other_mod]
                    assert existing is not None
                    self.module_cli_groups[other_mod] = existing | extra
        # A module's own scan can't see calls to an importlib.resources.files
        # it re-exports, so whoever uses that name selects every group.
        for mod, scan in self.scans.items():
            if scan is None:
                continue
            resource_names = {
                entry[1]
                for entry in scan.get("module_exports", ())
                if entry[0] == "from"
                and entry[2] == "importlib.resources"
                and entry[3] == "files"
            }
            if not resource_names:
                continue
            for other_mod, attrs in external_uses.get(mod, {}).items():
                if (
                    attrs is None
                    or attrs & resource_names
                    or any(
                        a.startswith("__") and a not in _INERT_MODULE_DUNDERS
                        for a in attrs
                    )
                ):
                    self.module_cli_groups[other_mod] = None
                    self.extra_cli_callers.add(other_mod)

    def _parse(self, file: Path) -> ast.Module:
        if self._parse_fn is not None:
            return self._parse_fn(file)
        return ast.parse(file.read_text(encoding="utf-8"))

    def _child_command_verified(self) -> bool:
        if (file := self.files.get(CHILD_COMMAND)) is None:
            return True
        try:
            return _is_verified_child_command(self._parse(file))
        except (SyntaxError, ValueError, OSError):
            return False

    def _boundary_reexport_scans(
        self, external_uses: dict[str, dict[str, set[str] | None]]
    ) -> dict[str, FileScan | None]:
        """Rescan modules that import CLI boundary names re-exported by a verified module.

        An importer's own scan cannot tell that ``from tests.test_owner import
        build_parser`` is the parser, so it is rescanned with those top-level
        imports pointed at the boundary module. Uses that cannot be remapped
        (star, module-attribute, nested or chained re-exports) fail closed as
        ``None``.
        """
        # reexports[mod][local] = (boundary module, attr or None for the module
        # itself); None marks a binding that cannot be remapped.
        reexports: dict[str, dict[str, tuple[str, str | None] | None]] = {}
        for mod, scan in self.scans.items():
            # A re-exporter whose own CLI scan failed is already a fail-closed
            # caller for everything that reaches it.
            if mod in CLI_BOUNDARY or scan is None or scan.get("cli_groups") is None:
                continue
            for entry in scan.get("module_exports", ()):
                if entry[0] == "from":
                    _, local, prefix, attr, full = entry
                    if (target := self._canonical_name(full)) in CLI_BOUNDARY:
                        reexports.setdefault(mod, {})[local] = (target, None)
                    elif (target := self._canonical_name(prefix)) in CLI_BOUNDARY:
                        reexports.setdefault(mod, {})[local] = (target, attr)
                elif entry[0] == "module":
                    _, local, module_name = entry
                    if (target := self._canonical_name(module_name)) in CLI_BOUNDARY:
                        reexports.setdefault(mod, {})[local] = (target, None)
                elif self._canonical_name(entry[1]) in CLI_BOUNDARY:
                    reexports.setdefault(mod, {})["*"] = None
        changed = True
        while changed:
            changed = False
            for mod, scan in self.scans.items():
                if mod in CLI_BOUNDARY or scan is None:
                    continue
                for entry in scan.get("module_exports", ()):
                    if entry[0] == "from":
                        _, local, prefix, attr, full = entry
                        source = reexports.get(self._canonical_name(prefix), {})
                        relayed = (
                            attr in source
                            or "*" in source
                            or self._canonical_name(full) in reexports
                        )
                    elif entry[0] == "module":
                        _, local, module_name = entry
                        relayed = self._canonical_name(module_name) in reexports
                    else:
                        local = "*"
                        relayed = self._canonical_name(entry[1]) in reexports
                    if relayed and local not in reexports.get(mod, {}):
                        reexports.setdefault(mod, {})[local] = None
                        changed = True
        used_by_importer: dict[str, set[str]] = {}
        rescans: dict[str, FileScan | None] = {}
        for reexporter, names in reexports.items():
            for importer, attrs in external_uses.get(reexporter, {}).items():
                if importer in CLI_BOUNDARY or importer == reexporter:
                    continue
                if attrs is None or "*" in names:
                    rescans[importer] = None
                    continue
                used = attrs & names.keys()
                reflective = any(
                    a.startswith("__") and a not in _INERT_MODULE_DUNDERS for a in attrs
                )
                if reflective or any(names[a] is None for a in used):
                    rescans[importer] = None
                elif used:
                    used_by_importer.setdefault(importer, set()).add(reexporter)
        for importer, reexporters in used_by_importer.items():
            if importer not in rescans:
                rescans[importer] = self._rescan_with_boundary_imports(
                    importer, {r: reexports[r] for r in reexporters}
                )
        return rescans

    def _rescan_with_boundary_imports(
        self, mod: str, reexports: dict[str, dict[str, tuple[str, str | None] | None]]
    ) -> FileScan | None:
        """Scan ``mod`` with top-level imports of re-exported boundary names remapped."""
        scan = self.scans[mod]
        assert scan is not None
        for kind, value in scan["ops"]:
            # Module-object bindings (``from tests import test_owner``) reach
            # the names through attributes, which the rescan cannot remap.
            if kind == "bound_module" and (
                names := reexports.get(self._canonical_name(value[0]))
            ):
                if value[1] is None or set(value[1]) & names.keys():
                    return None
        file = self.files[mod]
        try:
            tree = (
                self._parse_fn(file)
                if self._parse_fn is not None
                else ast.parse(file.read_text(encoding="utf-8"))
            )
        except (SyntaxError, ValueError, OSError):
            return None
        is_package = file.name == "__init__.py"
        package = mod if is_package else mod.rpartition(".")[0]

        def reexported_names(
            node: ast.ImportFrom,
        ) -> dict[str, tuple[str, str | None] | None]:
            prefix = node.module or ""
            if node.level:
                parts = package.split(".")
                prefix = ".".join(parts[: len(parts) - node.level + 1])
                if node.module:
                    prefix += "." + node.module
            return reexports.get(self._canonical_name(prefix), {})

        top_level = set(tree.body)
        for node in _runtime_nodes(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node not in top_level
                and any(a.name in reexported_names(node) for a in node.names)
            ):
                return None
        body: list[ast.stmt] = []
        for stmt in tree.body:
            names = reexported_names(stmt) if isinstance(stmt, ast.ImportFrom) else {}
            if not names:
                body.append(stmt)
                continue
            assert isinstance(stmt, ast.ImportFrom)
            kept: list[ast.alias] = []
            for alias in stmt.names:
                target = names.get(alias.name)
                if target is None:
                    kept.append(alias)
                    continue
                boundary, attr = target
                local = alias.asname or alias.name
                if attr is None:
                    body.append(ast.Import(names=[ast.alias(boundary, local)]))
                else:
                    body.append(
                        ast.ImportFrom(
                            boundary,
                            [ast.alias(attr, None if local == attr else local)],
                            0,
                        )
                    )
            if kept:
                body.append(ast.ImportFrom(stmt.module, kept, stmt.level))
        remapped = ast.fix_missing_locations(ast.Module(body, tree.type_ignores))
        return scan_module(mod, is_package, remapped)

    @staticmethod
    def checkout_files(root: Path) -> dict[str, Path]:
        files = {}
        if (conftest := root / "conftest.py").is_file():
            files["conftest"] = conftest
        for base in (root / "src", root):
            directories = (
                ("wgsextract_cli",) if base.name == "src" else ("tests", "scripts")
            )
            for directory in directories:
                for file in (base / directory).rglob("*.py"):
                    parts = file.relative_to(base).with_suffix("").parts
                    name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
                    files[name] = file
        return files

    def _canonical_name(self, name: str) -> str:
        # pytest's pythonpath includes tests/, so `import smoke_utils` loads
        # tests/smoke_utils.py just as `import test_reader` loads a test module.
        first = name.split(".", 1)[0]
        if first not in self.files and f"tests.{first}" in self.files:
            return f"tests.{name}"
        return name

    def module(self, name: str) -> set[str]:
        name = self._canonical_name(name)
        parts = name.split(".")
        return {
            ".".join(parts[:length])
            for length in range(1, len(parts) + 1)
            if ".".join(parts[:length]) in self.files
        }

    def _resolve_lazy_bindings(self) -> None:
        """Propagate module-level re-exports of lazy packages (and their parents)."""
        if not self.lazy_exports:
            return
        relevant: set[str] = set(self.lazy_exports)
        for pkg in self.lazy_exports:
            parts = pkg.split(".")
            for length in range(1, len(parts)):
                relevant.add(".".join(parts[:length]))
        bindings = self.lazy_bindings
        for mod, scan in self.scans.items():
            if scan is None:
                continue
            for entry in scan.get("module_exports", ()):
                kind = entry[0]
                if kind == "module":
                    _, local, target = entry
                    canonical = self._canonical_name(target)
                    if canonical in relevant:
                        bindings.setdefault(mod, {}).setdefault(local, set()).add(
                            canonical
                        )
                elif kind == "from":
                    _, local, _prefix, _attr, full = entry
                    canonical = self._canonical_name(full)
                    if canonical in relevant:
                        bindings.setdefault(mod, {}).setdefault(local, set()).add(
                            canonical
                        )
        changed = True
        while changed:
            changed = False
            for mod, scan in self.scans.items():
                if scan is None:
                    continue
                for entry in scan.get("module_exports", ()):
                    kind = entry[0]
                    if kind == "from":
                        _, local, prefix, attr, _full = entry
                        if not prefix:
                            continue
                        forwarded = bindings.get(self._canonical_name(prefix), {}).get(
                            attr
                        )
                        if not forwarded:
                            continue
                        dest = bindings.setdefault(mod, {}).setdefault(local, set())
                        before = len(dest)
                        dest.update(forwarded)
                        if len(dest) > before:
                            changed = True
                    elif kind == "star":
                        _, prefix = entry
                        source = bindings.get(self._canonical_name(prefix))
                        if not source:
                            continue
                        for attr, forwarded in source.items():
                            dest = bindings.setdefault(mod, {}).setdefault(attr, set())
                            before = len(dest)
                            dest.update(forwarded)
                            if len(dest) > before:
                                changed = True

    def _lazy_targets_under(self, target: str) -> set[str]:
        """Fail open to all lazy exports for ``target`` or any lazy package under it."""
        result: set[str] = set()
        if target in self.lazy_exports:
            result.update(self._lazy_targets(target, None, fail_open_all=True))
        prefix = target + "."
        for pkg in self.lazy_exports:
            if pkg.startswith(prefix):
                result.update(self._lazy_targets(pkg, None, fail_open_all=True))
        return result

    def _bound_lazy_targets(self, target_mod: str, attrs: list[str] | None) -> set[str]:
        """Resolve lazy targets for a bound module or a re-exported lazy binding."""
        result: set[str] = set()
        canonical = self._canonical_name(target_mod)
        direct_targets: set[str] = set()
        if canonical in self.lazy_exports or any(
            pkg.startswith(canonical + ".") for pkg in self.lazy_exports
        ):
            direct_targets.add(canonical)
        prefix, sep, attr_name = canonical.rpartition(".")
        if sep and (forwarded := self.lazy_bindings.get(prefix, {}).get(attr_name)):
            direct_targets.update(forwarded)
        for target in direct_targets:
            if target in self.lazy_exports:
                if attrs is None:
                    result.update(self._lazy_targets(target, None, fail_open_all=True))
                else:
                    for attr in attrs:
                        result.update(self._lazy_targets(target, attr))
            elif attrs is None:
                result.update(self._lazy_targets_under(target))
            else:
                for attr in attrs:
                    result.update(self._lazy_targets_under(f"{target}.{attr}"))
        if mod_bindings := self.lazy_bindings.get(canonical):
            if attrs is None:
                for targets in mod_bindings.values():
                    for target in targets:
                        result.update(self._lazy_targets_under(target))
            else:
                for attr in attrs:
                    if attr in mod_bindings:
                        for target in mod_bindings[attr]:
                            result.update(self._lazy_targets_under(target))
        return result

    def _lazy_targets(
        self, pkg: str, attr: str | None, *, fail_open_all: bool = False
    ) -> set[str]:
        table = self.lazy_exports.get(pkg)
        if not table:
            return set()
        if fail_open_all or attr is None or attr in {"*", "__getattr__"}:
            targets: set[str] = set()
            for target_mod in table.values():
                targets.update(self.module(target_mod))
            return targets
        if attr in table:
            return self.module(table[attr])
        if attr in self.lazy_defined.get(pkg, ()):
            return set()
        if f"{pkg}.{attr}" in self.files:
            return self.module(f"{pkg}.{attr}")
        targets = set()
        for target_mod in table.values():
            targets.update(self.module(target_mod))
        return targets

    def resolve(
        self, name: str, file: Path, scan: FileScan
    ) -> tuple[set[str], set[str]]:
        """Replay a module's scan against this checkout's modules."""
        package = name if file.name == "__init__.py" else name.rpartition(".")[0]
        result = self.module(package) - {name}
        references: set[str] = set()
        for kind, value in scan["ops"]:
            if kind == "statement":
                result.update(self.module(value))
            elif kind == "import":
                result.update(self.module(value))
                result.update(self._bound_lazy_targets(value, None))
            elif kind == "from_attr":
                prefix, attr = value
                canonical_prefix = self._canonical_name(prefix)
                if canonical_prefix in self.lazy_exports:
                    result.update(self._lazy_targets(canonical_prefix, attr))
                elif attr == "*" and (
                    mod_bindings := self.lazy_bindings.get(canonical_prefix)
                ):
                    for targets in mod_bindings.values():
                        for target in targets:
                            result.update(self._lazy_targets_under(target))
            elif kind == "bound_module":
                target_mod, attrs = value
                result.update(self._bound_lazy_targets(target_mod, attrs))
            elif kind == "reference":
                references.update(self.module(value))
                for pkg in self.lazy_exports:
                    if value == pkg:
                        references.update(
                            self._lazy_targets(pkg, None, fail_open_all=True)
                        )
                    elif value.startswith(pkg + "."):
                        attr = value[len(pkg) + 1 :].split(".", 1)[0]
                        references.update(self._lazy_targets(pkg, attr))
                for mod, mod_bindings in self.lazy_bindings.items():
                    if not value.startswith(mod + "."):
                        continue
                    rest = value[len(mod) + 1 :]
                    attr, _, tail = rest.partition(".")
                    if attr not in mod_bindings:
                        continue
                    for target in mod_bindings[attr]:
                        if target in self.lazy_exports and tail:
                            references.update(
                                self._lazy_targets(target, tail.split(".", 1)[0])
                            )
                        else:
                            references.update(self._lazy_targets_under(target))
            elif kind == "registry" and all(
                target in self.files for _, target in value
            ):
                if name == COMMAND_REGISTRY:
                    self.registry_map = dict(value)
                for _, target in value:
                    result.update(self.module(target))
            else:
                self.unsafe.add(name)
        return result, references

    @staticmethod
    def _traverse(
        edges: dict[str, set[str]], seeds: set[str] | list[str], seen: set[str]
    ) -> None:
        pending = [node for node in seeds if node not in seen]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            pending.extend(edges.get(current, set()) - seen)

    def reaches(self, name: str, *, imports_only: bool = False) -> frozenset[str]:
        key = (name, imports_only)
        if key in self.reach_cache:
            return self.reach_cache[key]
        full_edges = self.import_edges if imports_only else self.edges
        if not self.lazy_cli_verified or name in CLI_BOUNDARY:
            seen: set[str] = set()
            self._traverse(full_edges, [name], seen)
            self.reach_cache[key] = frozenset(seen)
            return self.reach_cache[key]
        base_edges = (
            self.import_edges_no_registry if imports_only else self.edges_no_registry
        )
        seen = set()
        self._traverse(base_edges, [name], seen)
        if COMMAND_REGISTRY not in seen:
            self.reach_cache[key] = frozenset(seen)
            return self.reach_cache[key]
        # Soundness fixpoint: expand only the CLI command groups invoked by
        # every reachable caller of CLI_BOUNDARY; fail closed to all groups if
        # any caller is unverified or invokes dynamic/help/unknown commands.
        expanded_callers: set[str] = set()
        expanded_regs: set[str] = set()
        while True:
            callers = {
                mod
                for mod in seen - CLI_BOUNDARY - expanded_callers
                if (base_edges.get(mod, set()) & CLI_BOUNDARY)
                or mod in self.extra_cli_callers
            }
            if not callers:
                if not expanded_callers:
                    self._traverse(full_edges, list(self.registry_map.values()), seen)
                break
            expanded_callers.update(callers)
            new_regs: set[str] = set()
            fail_closed = False
            for caller in callers:
                groups = self.module_cli_groups.get(caller)
                if groups is None:
                    fail_closed = True
                    break
                for cmd in groups:
                    reg_mod = self.registry_map[cmd]
                    if reg_mod not in expanded_regs:
                        new_regs.add(reg_mod)
            if fail_closed:
                self._traverse(full_edges, list(self.registry_map.values()), seen)
                break
            if not new_regs:
                break
            expanded_regs.update(new_regs)
            self._traverse(base_edges, new_regs, seen)
        self.reach_cache[key] = frozenset(seen)
        return self.reach_cache[key]

    def shortest_path(
        self, source: str, target: str, *, imports_only: bool = False
    ) -> list[str] | None:
        """Return a shortest edge path from ``source`` to ``target`` under effective selection edges."""
        reached = self.reaches(source, imports_only=imports_only)
        if target not in reached:
            return None
        if source == target:
            return [source]
        full_edges = self.import_edges if imports_only else self.edges
        queue: deque[tuple[str, list[str]]] = deque([(source, [source])])
        visited = {source}
        while queue:
            current, path = queue.popleft()
            for neighbor in sorted(full_edges.get(current, ())):
                if neighbor not in reached or neighbor in visited:
                    continue
                next_path = [*path, neighbor]
                if neighbor == target:
                    return next_path
                visited.add(neighbor)
                queue.append((neighbor, next_path))
        return None

    def fixture_dependencies(
        self, directory: Path, *, imports_only: bool = False
    ) -> set[str]:
        """Tests implicitly import conftest and its shared helper dependencies."""
        key = (directory, imports_only)
        if key in self.fixture_cache:
            return self.fixture_cache[key]
        dependencies: set[str] = set()

        for parent in (directory, *directory.parents):
            if not parent.is_relative_to(self.root):
                break
            conftest = parent / "conftest.py"
            name = ".".join(conftest.relative_to(self.root).with_suffix("").parts)
            if name in self.files:
                dependencies.update(self.reaches(name, imports_only=imports_only))
        self.fixture_cache[key] = dependencies
        return dependencies


@dataclass(frozen=True)
class SelectionContext:
    tests: dict[str, str]
    by_path: dict[str, str]
    direct_closures: dict[str, frozenset[str]]
    closures: dict[str, frozenset[str]]
