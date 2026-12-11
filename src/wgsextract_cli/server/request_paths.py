"""Apply server path and deletion policy to typed requests."""

import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import Params, param_fields, with_config_defaults
from wgsextract_cli.core.folder_scope import FolderScope, PathRefusal, is_network_path

from .request_validation import REFERENCE_REMOVAL, RequestError

# What follows the contig of an interval (chr1:1-100, X:1,000-): a drive
# letter followed by it on Windows is still a region, not a file path.
_INTERVAL_END = re.compile(r"(?:\d[\d,]*(-[\d,]*)?|-\d[\d,]*)")


class PathGuard(FolderScope):
    """Apply the shared path policy to typed server requests."""

    def __init__(
        self,
        roots: Iterable[str | os.PathLike[str]],
        *,
        allow_destructive: bool = False,
        allow_reference_removal: bool = False,
        catalog_root: Path | None = None,
        pathmod: Any = os.path,
    ) -> None:
        super().__init__(roots, pathmod=pathmod)
        self.allow_destructive = allow_destructive
        self.allow_reference_removal = allow_reference_removal
        self.catalog_root = catalog_root

    def refusal(self, path: str | os.PathLike[str]) -> PathRefusal | None:
        refusal = super().refusal(path)
        if (
            refusal != "outside"
            or self.catalog_root is None
            or self.pathmod is not os.path
        ):
            return refusal
        raw = os.fspath(path)
        if "\0" in raw or is_network_path(raw):
            return refusal
        text = os.path.expanduser(raw)
        if not os.path.isabs(text):
            return refusal
        from .library_mygenomes import catalogued_allowed_paths

        allowed = catalogued_allowed_paths(self.catalog_root)
        if not allowed:
            return refusal
        lexical = os.path.normcase(os.path.normpath(os.path.abspath(text)))
        if lexical in {os.path.normcase(item) for item in allowed}:
            return None
        return refusal

    def allows_in_roots(self, path: str | os.PathLike[str]) -> bool:
        """Whether ``path`` is inside ``self.roots`` (ignoring catalogued external files)."""
        return super().refusal(path) is None

    def effective_allowed(self) -> list[str]:
        """Allowed root directories plus exact catalogued external file paths."""
        roots = [os.fspath(root) for root in self.roots]
        if self.catalog_root is None:
            return roots
        from .library_mygenomes import catalogued_allowed_paths

        extra = catalogued_allowed_paths(self.catalog_root)
        return [*roots, *sorted(extra)] if extra else roots

    def check_path(self, name: str, value: str | os.PathLike[str]) -> None:
        text = os.fspath(value)
        refusal = self.refusal(text)
        if refusal == "nul":
            raise RequestError(400, "usage", f"{name!r} contains a NUL character.")
        if refusal == "relative":
            expanded = self.pathmod.expanduser(text)
            raise RequestError(
                400, "usage", f"{name!r} must be an absolute path, not {expanded!r}."
            )
        if refusal == "outside":
            raise RequestError(
                403,
                "path_not_allowed",
                f"{name!r}: {text} is outside the folders this server may use "
                "(serve --allow DIR, or config server_allowed_paths).",
            )

    def check(self, params: Params) -> Params:
        self.check_request(params)
        return self.check_locations(params)

    def check_request(self, params: Params) -> None:
        """Check user-supplied paths and permissions before resolving defaults."""
        if params.deletes_data() and not (
            self.allow_destructive
            or (
                self.allow_reference_removal
                and params.COMMAND.replace(" ", "/") == REFERENCE_REMOVAL
            )
        ):
            raise RequestError(
                403,
                "destructive",
                f"{params.COMMAND} would delete data; the server does that only "
                "when started with serve --allow-destructive.",
            )
        if (
            params.COMMAND.replace(" ", "/") == REFERENCE_REMOVAL
            and not self.allow_destructive
            and not getattr(params, "expected", None)
        ):
            raise RequestError(
                400,
                "usage",
                "Confirm the current catalog entry with its removal token.",
            )
        self._check_paths(params)

    def check_locations(self, params: Params) -> Params:
        """Check effective paths after the caller has authorized the operation."""
        self._check_paths(params)
        params = with_config_defaults(params, only={"outdir"})
        self.check_effective_locations(params)
        return params

    def check_effective_locations(self, params: Params) -> None:
        """Check the resolved public paths and those implied by the operation."""
        self.check_explicit_locations(params)
        self.check_implied_locations(params)

    def check_explicit_locations(self, params: Params) -> None:
        """Check explicit path fields without expanding implied paths."""
        self._check_paths(params)

    def check_implied_locations(self, params: Params) -> None:
        """Check paths implied by the operation beyond its explicit fields."""
        for name, path in params.implied_paths():
            self.check_path(name, path)

    def _check_paths(self, params: Params) -> None:
        for item in param_fields(type(params)):
            value = getattr(params, item.name)
            for path in value if isinstance(value, tuple) else (value,):
                if isinstance(path, Path):
                    self.check_path(item.name, path)
                elif isinstance(path, str) and item.spec.splits:
                    for one in item.spec.splits(params, path):
                        self._check_text(item.name, one)
                elif isinstance(path, str) and item.spec.may_name_file:
                    self._check_text(item.name, path)
                elif isinstance(path, str) and item.spec.expression and "@" in path:
                    raise RequestError(
                        403,
                        "path_not_allowed",
                        f"{item.name!r}: a server request can't read a file "
                        "with an @FILE operand.",
                    )

    def _check_text(self, name: str, text: str) -> None:
        """A text value that names a file when one exists there (a BED file
        given as a region): written like a path, it must be an allowed one;
        a bare name must not be a file in the server's working folder.
        On Windows an interval such as ``X:1-100`` counts as a bare name, so
        it is refused only when a file of that name exists."""
        pathmod = self.pathmod
        if text.startswith("~"):
            # The command would use it literally: a `~` folder here.
            raise RequestError(
                400, "usage", f"{name!r}: name a file by its absolute path, not ~."
            )
        drive, rest = pathmod.splitdrive(text)
        if (
            "/" in text
            or "\\" in text
            or pathmod.isabs(text)
            # D:evil.bam is in D's working folder; X:1-100 is an interval.
            or (drive and not _INTERVAL_END.fullmatch(rest))
            or is_network_path(text)
        ):
            self.check_path(name, text)
        elif pathmod.exists(text):
            raise RequestError(
                400, "usage", f"{name!r}: name a file by its absolute path."
            )
