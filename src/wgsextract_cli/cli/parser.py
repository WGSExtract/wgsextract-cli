# PEP 810 (Python 3.15+): defer formatting and command-registry lookups until needed.
__lazy_modules__ = [
    "textwrap",
    "difflib",
    "wgsextract_cli.cli.help",
]

import argparse
import sys
import textwrap
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

from wgsextract_cli.commands.registry import (
    COMMAND_MODULES,
    COMMAND_TIERS,
    CommandRegistration,
)
from wgsextract_cli.core.config import (
    config_layer_paths,
    get_config_path,
    setting_origins,
    settings,
)
from wgsextract_cli.core.messages import CLI_HELP
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.paths import ONLINE_ONLY_APPROVAL_FLAG
from wgsextract_cli.core.storage_options import WORKING_COPY_MODES
from wgsextract_cli.core.thread_count import parse_thread_count

from .argv import config_path_from_argv as config_path_from_argv
from .argv import register_version, use_instead
from .config_view import configuration_rows, configured_thread_count
from .help import (
    COMMAND_METAVAR,
    advanced_note,
    apply_help_metadata,
    command_contract,
    command_map,
    did_you_mean,
    resolve_command,
    run_help,
    unknown_command_message,
    unknown_option_message,
    use_color,
)
from .help import print_full_help as print_full_help  # re-exported

if TYPE_CHECKING:
    DEFAULT_CONFIG: str


def __getattr__(name: str) -> Any:
    if name == "DEFAULT_CONFIG":
        from wgsextract_cli.core.settings_schema import default_config_template

        return default_config_template()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


GLOBAL_OPTIONS_TITLE = "global options"


class WgsArgumentParser(argparse.ArgumentParser):
    """An ArgumentParser that rejects a global option given with different
    values before and after a command (``--input a inspect --input b``),
    suggests close matches for a mistyped command, option or choice, leaves
    advanced options out of --help (--help-all shows them), and ends a
    command's help with its examples and outputs."""

    # Set by help.apply_help_metadata; shown only by --help-all.
    advanced_actions: list[argparse.Action] = []
    show_advanced = False
    _parsing_args: list[str] = []
    # What was typed before this parser's own arguments, command names excluded.
    _typed_before: list[str] = []

    def format_help(self) -> str:
        with self._advanced_hidden():
            text = super().format_help()
        if self.advanced_actions and not self.show_advanced:
            text += "\n" + advanced_note(self.prog, len(self.advanced_actions))
        if path := self.get_default("_command"):
            from wgsextract_cli.commands._certification import find_certification

            if certification := find_certification(path):
                text += f"\n{certification.describe()}\n"
                if certification.links:
                    text += "\n".join(certification.links) + "\n"
            text += command_contract(path, getattr(self, "deprecation", None))
        return text

    def format_usage(self) -> str:
        with self._advanced_hidden():
            return super().format_usage()

    @contextmanager
    def _advanced_hidden(self) -> Iterator[None]:
        """Suppress the advanced options (unless --help-all), and --help-all
        itself where there are none."""
        hide = [] if self.show_advanced else list(self.advanced_actions)
        if not self.advanced_actions:
            hide += [a for a in self._actions if isinstance(a, _HelpAllAction)]
        saved = [(action, action.help) for action in hide]
        for action in hide:
            action.help = argparse.SUPPRESS
        try:
            yield
        finally:
            for action, help_text in saved:
                action.help = help_text

    def error(self, message: str) -> NoReturn:
        if replacement := self._replacement():
            problem = message.partition(". ")[0].rstrip(".")
            message = f"{problem}. {use_instead(replacement)}"
        elif message.endswith(f": {COMMAND_METAVAR}"):
            group = self.prog.partition(" ")[2]
            message = (
                f"give a subcommand: {', '.join(self._subcommands())}. "
                f"See 'wgsextract help {group}'."
            )
        super().error(message)

    def _replacement(self) -> list[str] | None:
        """What replaced the retired command line being parsed, if it is one."""
        from wgsextract_cli.core.command_migration import (
            RENAMED_COMMANDS,
            current_command,
        )

        path = self.prog.split()[1:]
        count = self._leading_options(self._parsing_args)
        leading, args = self._parsing_args[:count], self._parsing_args[count:]
        # A name such as `library facts` is now a group: a mistyped subcommand
        # of it isn't the retired command.
        if " ".join(path) in RENAMED_COMMANDS and args and args[0][:1] != "-":
            return None
        # Usually the options can stay where they are; ones between a group and a
        # retired subcommand (`ref --ref X clinvar`) move before the command.
        if current := current_command([*path, *self._parsing_args]):
            leading = []
        else:
            current = current_command([*path, *args])
        if current is None:
            return None
        # Keep every option typed before the command: dropping --ref or --config
        # would point the suggestion at other files.
        return ["wgsextract", *self._typed_before, *leading, *current]

    def _leading_options(self, args: Sequence[str]) -> int:
        """How many arguments at the start of ``args`` are options this parser
        knows, with their values."""
        index = 0
        while index < len(args) and args[index][:1] == "-" and args[index] != "--":
            name, has_value, _ = args[index].partition("=")
            action = self._option_string_actions.get(name)
            if action is None:
                matches = self._get_option_tuples(args[index])
                if len(matches) != 1:
                    break
                action = matches[0][0]
                # `-t4` carries its value.
                has_value = has_value or (
                    "=" if name[:2] != "--" and len(name) > 2 else ""
                )
            index += 1 if has_value or action.nargs == 0 else 2
        return min(index, len(args))

    def _subcommands(self) -> list[str]:
        return [
            str(name)
            for action in self._actions
            if isinstance(action, argparse._SubParsersAction)
            for name in action.choices
        ]

    def _check_value(self, action: argparse.Action, value: Any) -> None:
        try:
            super()._check_value(action, value)
        except argparse.ArgumentError as error:
            if isinstance(action, argparse._SubParsersAction):
                # "info --inptu x": x is only taken for a subcommand because
                # --inptu is unknown, so report the option.
                unknown = self._unknown_option_before(str(value))
                message = (
                    unknown_option_message(self.prog, unknown, self._long_options())
                    if unknown
                    else unknown_command_message(
                        self.prog.partition(" ")[2], value, action.choices
                    )
                )
                raise argparse.ArgumentError(None, message) from None
            hint = did_you_mean(str(value), action.choices or ())
            if not hint:
                raise
            raise argparse.ArgumentError(action, f"{error.message}. {hint}") from None

    def _deferred_ambiguous_option(self, arg_string: str) -> Any:
        """Defer an ambiguous prefix match until this parser consumes it.

        Python 3.10 and 3.11 call ``self.error`` inside ``_parse_optional``
        while scanning tokens ahead of a subcommand, rejecting subcommand
        options like ``library examples get --all`` against parent
        ``--allow-*`` globals. Returning an action that raises only if
        consumed gives the same behaviour on Python 3.10 through 3.13+.
        """
        if (
            not arg_string
            or arg_string[0] not in self.prefix_chars
            or len(arg_string) == 1
            or arg_string in self._option_string_actions
        ):
            return None
        option_prefix, sep, _ = arg_string.partition("=")
        if sep and option_prefix in self._option_string_actions:
            return None
        option_tuples = self._get_option_tuples(arg_string)
        if len(option_tuples) <= 1:
            return None
        action = _AmbiguousOptionAction(arg_string, [item[1] for item in option_tuples])
        return self._format_parse_optional_match(action, arg_string)

    def _format_parse_optional_match(
        self, action: argparse.Action, arg_string: str
    ) -> Any:
        """Match the runtime ``argparse._parse_optional`` return shape.

        CPython changed ``_parse_optional`` across patch releases (3-tuple in
        3.10–3.11.8 and 3.12.0, 4-tuple in 3.11.9+, list of 4-tuples in
        3.12.7+), so probe a known exact option instead of branching on
        ``sys.version_info``.
        """
        known_option = next(iter(self._option_string_actions))
        probe: Any = argparse.ArgumentParser._parse_optional(self, known_option)
        is_list = isinstance(probe, list)
        sample = probe[0] if is_list else probe
        entry = (
            (action, arg_string, None, None)
            if len(sample) == 4
            else (action, arg_string, None)
        )
        return [entry] if is_list else entry

    def _parse_optional(self, arg_string):  # type: ignore[no-untyped-def]
        if (deferred := self._deferred_ambiguous_option(arg_string)) is not None:
            return deferred
        # A command without subcommands knows every option it accepts, so an
        # unknown one is an error now, with a suggestion, rather than an
        # "unrecognized arguments" error (or a misread value) later.
        result = super()._parse_optional(arg_string)
        if not self._has_subcommands() and _is_unknown_option(result):
            self.error(
                unknown_option_message(self.prog, arg_string, self._long_options())
            )
        return result

    def _has_subcommands(self) -> bool:
        return any(isinstance(a, argparse._SubParsersAction) for a in self._actions)

    def _long_options(self) -> list[str]:
        return [o for o in self._option_string_actions if o.startswith("--")]

    def _unknown_option_before(self, value: str) -> str | None:
        """The first unknown option before value in this parser's arguments."""
        for token in self._parsing_args:
            if token in (value, "--"):
                break
            if self._deferred_ambiguous_option(token) is not None:
                continue
            if _is_unknown_option(argparse.ArgumentParser._parse_optional(self, token)):
                return token
        return None

    def parse_known_args(self, args=None, namespace=None):  # type: ignore[no-untyped-def]
        self._parsing_args = list(sys.argv[1:] if args is None else args)
        self._typed_before = []
        parent = _active_parser.get()
        if parent is not None:
            # The parent passes on everything after the command name.
            count = len(parent._parsing_args) - len(self._parsing_args) - 1
            self._typed_before = [
                *parent._typed_before,
                *parent._parsing_args[: max(count, 0)],
            ]
        active = _active_parser.set(self)
        try:
            if _global_values.get() is not None:  # a subcommand of this parse
                return super().parse_known_args(args, namespace)
            token = _global_values.set({})
            try:
                result = super().parse_known_args(args, namespace)
                _finish_globals(result[0], _global_values.get() or {})
                return result
            finally:
                _global_values.reset(token)
        finally:
            _active_parser.reset(active)


def _is_unknown_option(parsed: Any) -> bool:
    """Whether a _parse_optional result is an option the parser doesn't know
    (a tuple before Python 3.12, a list of tuples after)."""
    if not parsed:
        return False
    first = parsed[0] if isinstance(parsed, list) else parsed
    return first[0] is None


class _AmbiguousOptionAction(argparse.Action):
    """Raise argparse's ambiguous-option error only when consumed."""

    def __init__(self, option_string: str, matches: list[str]) -> None:
        super().__init__(
            option_strings=[option_string], dest=argparse.SUPPRESS, nargs=0
        )
        self._matches = matches

    def __call__(  # type: ignore[no-untyped-def]
        self, parser, namespace, values, option_string=None
    ) -> None:
        message = (
            f"ambiguous option: {option_string} could match {', '.join(self._matches)}"
        )
        raise argparse.ArgumentError(None, message)


class _HelpAllAction(argparse._HelpAction):
    """--help-all: --help with the advanced options included."""

    def __call__(  # type: ignore[no-untyped-def]
        self, parser, namespace, values, option_string=None
    ) -> None:
        parser.show_advanced = True
        try:
            parser.print_help()
        finally:
            parser.show_advanced = False
        parser.exit()


class RootArgumentParser(WgsArgumentParser):
    """The top-level parser: its help is the tiered command map, then the
    global options."""

    command_loader: Callable[[str | None], None] | None = None

    def format_help(self) -> str:
        formatter = self._get_formatter()
        formatter.add_usage(self.usage, self._actions, self._mutually_exclusive_groups)
        formatter.add_text(self.description)
        head = formatter.format_help()
        formatter = self._get_formatter()
        for group in self._action_groups:
            actions = [
                action
                for action in group._group_actions
                if not isinstance(action, argparse._SubParsersAction)
            ]
            if actions:
                formatter.start_section(group.title)
                formatter.add_text(group.description)
                formatter.add_arguments(actions)
                formatter.end_section()
        return f"{head}\n{command_map(use_color())}\n{formatter.format_help()}"

    def parse_args(self, args=None, namespace=None):  # type: ignore[no-untyped-def]
        # An unknown option left over by a command that has subcommands
        # ("info --inptu") gets a suggestion from that command's options.
        namespace, extras = self.parse_known_args(args, namespace)  # type: ignore[no-untyped-call]
        if extras:
            path = getattr(namespace, "_command", "").split()
            command = cast(WgsArgumentParser, resolve_command(self, path))
            for extra in extras:
                if _is_unknown_option(command._parse_optional(extra)):  # type: ignore[no-untyped-call]
                    command.error(
                        unknown_option_message(
                            command.prog, extra, command._long_options()
                        )
                    )
            self.error(f"unrecognized arguments: {' '.join(extras)}")
        return namespace


# dest -> parser -> (action, option string, value): the last occurrence of
# each global option at each command level of the current parse.
_GlobalValues = dict[
    str, dict[argparse.ArgumentParser, tuple[argparse.Action, str, Any]]
]
_global_values: ContextVar[_GlobalValues | None] = ContextVar(
    "wgsextract_global_values", default=None
)


_active_parser: ContextVar[WgsArgumentParser | None] = ContextVar(
    "wgsextract_active_parser", default=None
)


def _finish_globals(namespace: argparse.Namespace, seen: _GlobalValues) -> None:
    """Combine repeatable options; reject conflicting single values."""
    for dest, levels in seen.items():
        (first_action, first_shown, first_value), *_ = levels.values()
        if isinstance(first_action, _GlobalAppend):
            setattr(
                namespace,
                dest,
                [item for _, _, values in levels.values() for item in values],
            )
            continue
        for parser, (action, shown, value) in levels.items():
            if value != first_value:
                error = argparse.ArgumentError(
                    action,
                    f"conflicting values '{first_shown}' and '{shown}'; give "
                    "a global option once, before or after the command",
                )
                parser.error(str(error))


class _GlobalOption(argparse.Action):
    """Mixin for global options: store as the base action does, and record
    the value per command level for _finish_globals."""

    is_global = True  # help.py lists these once, not per command
    advanced_global = False

    def __call__(  # type: ignore[no-untyped-def]
        self, parser, namespace, values, option_string=None
    ) -> None:
        probe = argparse.Namespace()
        super().__call__(parser, probe, values, option_string)
        value = getattr(probe, self.dest)
        seen = _global_values.get()
        if seen is not None:
            shown = option_string or self.dest
            if self.nargs != 0:
                # --threads auto parses to None.
                shown += f" {'auto' if value is None else value}"
            seen.setdefault(self.dest, {})[parser] = (self, shown, value)
        setattr(namespace, self.dest, value)


class _GlobalStore(_GlobalOption, argparse._StoreAction):
    pass


class _GlobalAppend(_GlobalOption, argparse._AppendAction):
    def __call__(  # type: ignore[no-untyped-def]
        self, parser, namespace, values, option_string=None
    ) -> None:
        argparse._AppendAction.__call__(self, parser, namespace, values, option_string)
        if (seen := _global_values.get()) is not None:
            seen.setdefault(self.dest, {})[parser] = (
                self,
                option_string or self.dest,
                getattr(namespace, self.dest),
            )


class _GlobalStoreTrue(_GlobalOption, argparse._StoreTrueAction):
    pass


class _GlobalBoolean(_GlobalOption, argparse.BooleanOptionalAction):
    pass


if TYPE_CHECKING:
    _SubParsers = argparse._SubParsersAction[argparse.ArgumentParser]
else:
    _SubParsers = argparse._SubParsersAction


class _LazySubParsers(_SubParsers):
    pending: dict[str, CommandRegistration]
    shared_parser: argparse.ArgumentParser
    root_parser: RootArgumentParser

    def __call__(self, parser, namespace, values, option_string=None):  # type: ignore[no-untyped-def]
        self.load(values[0])
        super().__call__(parser, namespace, values, option_string)

    def load(self, name: str | None = None) -> None:
        pending = self.pending
        names = list(pending) if name is None else [name]
        if not any(key in pending for key in names):
            return
        for key in names:
            if key not in pending:
                continue
            registration = pending.pop(key)
            self.choices.pop(key)
            self._choices_actions[:] = [
                action for action in self._choices_actions if action.dest != key
            ]
            registration.register(self, self.shared_parser)
        _walk_commands(self.root_parser, self.shared_parser)
        apply_help_metadata(self.root_parser)


def build_parser(
    *, lazy: bool = False
) -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    """Return the CLI parser and the parent parser that commands inherit
    global options from.

    Global options are accepted on every parser in the tree, so they work
    before or after the command at any depth (``wgsextract --input x call small``
    and ``wgsextract call small --input x`` are the same). Only the top-level
    help lists them in full; each command's help names them in one line.

    With ``lazy=True``, parsing loads only the selected command group.
    Help traversal loads the groups it needs; top-level help and version
    need neither the typed API nor execution modules.
    """
    base_parser = argparse.ArgumentParser(
        add_help=False, argument_default=argparse.SUPPRESS
    )
    add_shared_arguments(base_parser)
    shared_parser = argparse.ArgumentParser(
        add_help=False, argument_default=argparse.SUPPRESS
    )
    add_shared_arguments(shared_parser, hidden=True)

    parser = RootArgumentParser(
        prog="wgsextract",
        usage="wgsextract [global options] <command> ...",
        description=CLI_HELP["description"],
        parents=[base_parser],
    )
    parser.set_defaults(
        debug=settings.get("debug_mode", False),
        quiet=settings.get("quiet_mode", False),
        input=settings.get("input_path"),
        outdir=settings.get("output_directory"),
        genome=None,
        ref=settings.get("reference_fasta"),
        threads=configured_thread_count(),
        memory=settings.get("memory_limit"),
        tmp_dir=settings.get("temp_directory"),
        atomic_output=settings.get("atomic_outputs", False),
        parent_pid=None,
        log_file=None,
        log_dir=settings.get("log_dir"),
        keep_awake=settings.get("keep_awake", False),
        json=False,
    )
    register_version(parser)
    parser.add_argument(
        "--full-help",
        "--help-all",
        action="store_true",
        help=CLI_HELP["arg_full_help"],
    )
    subparsers = parser.add_subparsers(
        dest="command",
        required=False,
        title="subcommands",
        metavar=COMMAND_METAVAR,
        prog="wgsextract",
        parser_class=WgsArgumentParser,
        action=_LazySubParsers if lazy else "parsers",
    )

    help_parser = subparsers.add_parser(
        "help",
        help="Show the command tree, list every command (--all), explain one "
        "command or a topic.",
        description="Without arguments, show the command tree. 'help --all' "
        "lists every command in one line each; 'help call small' shows one "
        "command's help; 'help topics' lists concept pages such as 'help "
        "references'. --json prints a compact command index, full schemas "
        "for a specific command, or topics as JSON. --all --json --full "
        "dumps every command's schema.",
    )
    help_parser.add_argument(
        "topic",
        nargs="*",
        metavar="COMMAND|TOPIC",
        help="A command or command path, e.g. 'call' or 'call small', or a topic "
        "from 'help topics'.",
    )
    help_parser.add_argument(
        "--all",
        dest="all_commands",
        action="store_true",
        help="List every command (under COMMAND, if given), one line each.",
    )
    help_parser.add_argument(
        "--full",
        action="store_true",
        help="Include full command schemas instead of the compact index. Requires --json.",
    )
    help_parser.set_defaults(func=lambda args: run_help(args, parser))

    config_parser = subparsers.add_parser(
        "config", help="Show configuration information."
    )
    config_parser.add_argument(
        "--show-origin",
        action="store_true",
        help="Show the config file that supplied each setting.",
    )
    config_parser.set_defaults(func=run_config)

    if lazy:
        lazy_subparsers = cast(_LazySubParsers, subparsers)
        lazy_subparsers.pending = {module.name: module for module in COMMAND_MODULES}
        lazy_subparsers.shared_parser = shared_parser
        lazy_subparsers.root_parser = parser
        parser.command_loader = lazy_subparsers.load
        summaries = {command.name: command.summary for command in COMMAND_TIERS}
        for name in lazy_subparsers.pending:
            subparsers.add_parser(name, help=summaries[name])
    else:
        for cmd_module in COMMAND_MODULES:
            cmd_module.register(
                cast("argparse._SubParsersAction[argparse.ArgumentParser]", subparsers),
                shared_parser,
            )

    _walk_commands(parser, shared_parser)
    apply_help_metadata(parser)
    return parser, base_parser


def _walk_commands(
    parser: argparse.ArgumentParser,
    shared_parser: argparse.ArgumentParser,
    prefix: str = "",
) -> None:
    """Give every subcommand parser the global options it lacks (command
    groups such as ``vcf`` don't inherit them) and a ``_command`` default
    naming its path ("call small"); a deeper parser's default wins. Aliases keep
    the canonical name."""
    seen: list[argparse.ArgumentParser] = []
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, subparser in action.choices.items():
            if any(subparser is done for done in seen):
                continue
            seen.append(subparser)
            path = f"{prefix} {name}".strip()
            if not all(a in subparser._actions for a in shared_parser._actions):
                try:
                    subparser._add_container_actions(shared_parser)
                except argparse.ArgumentError as e:
                    raise RuntimeError(
                        f"'wgsextract {path}' defines an option that clashes "
                        f"with a global option: {e}. Rename the local option."
                    ) from e
            if "--help-all" not in subparser._option_string_actions:
                subparser.add_argument(
                    "--help-all",
                    action=_HelpAllAction,
                    help="Show this help with the advanced options too, and exit.",
                )
            subparser.set_defaults(_command=path)
            _walk_commands(subparser, shared_parser, path)


def _nonnegative_storage_number(text: str) -> float:
    import math

    try:
        number = float(text)
        if number >= 0 and math.isfinite(number):
            return number
    except (ValueError, OverflowError):
        pass
    raise argparse.ArgumentTypeError("must be a finite non-negative number")


def add_shared_arguments(
    base_parser: argparse.ArgumentParser, *, hidden: bool = False
) -> None:
    """Add the global options to base_parser, in a "global options" group.

    hidden=True (for subcommands) leaves them out of usage lines and lists
    them in one line in the group description instead.
    """
    group = base_parser.add_argument_group(
        GLOBAL_OPTIONS_TITLE,
        "Accepted before or after the command, e.g. 'wgsextract inspect --input "
        "x.bam'. Different values before and after the command are an error.",
    )
    actions = {
        "store": _GlobalStore,
        "append": _GlobalAppend,
        "store_true": _GlobalStoreTrue,
        argparse.BooleanOptionalAction: _GlobalBoolean,
    }

    def add(*flags: str, advanced: bool = False, **kwargs: Any) -> None:
        kwargs["action"] = actions[kwargs.get("action", "store")]
        kwargs.setdefault("default", argparse.SUPPRESS)
        if hidden:
            kwargs["help"] = argparse.SUPPRESS
        action = group.add_argument(*flags, **kwargs)
        assert isinstance(action, _GlobalOption)
        action.advanced_global = advanced

    add("--input", "-i", help=CLI_HELP["arg_input"])
    add("--outdir", "-o", help=CLI_HELP["arg_outdir"])
    add(
        "--genome",
        help=(
            "Genome ID: a folder in the My Genomes library, such as joe or "
            "test-1000genomes/<id>. Uses that folder for inputs and outputs."
        ),
    )
    add("--ref", help=CLI_HELP["arg_ref"])
    add(
        "--threads",
        "-t",
        type=_thread_count_arg,
        metavar="N|auto",
        help=CLI_HELP["arg_threads"],
    )
    add("--memory", "-m", help=CLI_HELP["arg_memory"])
    add(
        "--tmp-dir",
        metavar="DIRECTORY",
        help="Existing writable scratch directory (overrides temp_directory).",
    )
    add(
        "--working-copies",
        choices=WORKING_COPY_MODES,
        help="SSD copy mode.",
        advanced=True,
    )
    add(
        "--working-copy-dir",
        metavar="DIRECTORY",
        help="SSD cache parent.",
        advanced=True,
    )
    add(
        "--working-copy-max-size",
        metavar="GIB",
        type=_nonnegative_storage_number,
        help="SSD cache cap (GiB).",
        advanced=True,
    )
    add(
        "--working-copy-idle-hours",
        metavar="HOURS",
        type=_nonnegative_storage_number,
        help="SSD cache idle hours.",
        advanced=True,
    )
    add(
        "--json",
        action="store_true",
        help="Print the result manifest (wgsextract.result/1) as JSON on stdout "
        "instead of human-readable output; logs stay on stderr.",
    )
    add("--card", action=argparse.BooleanOptionalAction, help=CLI_HELP["arg_card"])
    add("--quiet", action="store_true", help="Suppress all informational logs.")
    add("--debug", action="store_true", help=CLI_HELP["arg_debug"])
    add(
        "--log-file",
        metavar="PATH",
        help="Write a DEBUG run log and companion provenance JSON (must be a new file).",
    )
    add(
        "--keep-awake",
        action=argparse.BooleanOptionalAction,
        help="Best-effort idle/sleep inhibition during this command; --no-keep-awake disables it.",
    )
    add(
        "--atomic-output",
        action=argparse.BooleanOptionalAction,
        help="Opt in to atomic publication (align always uses it, even with "
        "--no-atomic-output); staged tool provenance paths may differ.",
    )
    add(
        "--config",
        dest="config_path",
        metavar="FILE",
        help="Read and save settings in this config.toml instead of the per-user one.",
    )
    add(
        "--network",
        choices=NETWORK_MODES,
        help="Override config.toml network_mode: full keeps existing opt-ins, "
        "low requires confirmation for bulk transfers, off blocks outbound access.",
    )
    add(
        "--allow-large-download",
        action="store_true",
        help="Confirm bulk transfers in low network mode; does not replace other opt-ins.",
    )
    add(
        ONLINE_ONLY_APPROVAL_FLAG,
        action="append",
        type=_online_only_approval_path,
        advanced=True,
        metavar="PATH",
        help="Allow downloading this exact online-only reference file for this run (repeatable).",
    )
    # Internal flags let workflows and the desktop app read result documents
    # without changing stdout, link child runs, and carry server read scope
    # and a parent run's refusal to read accessions as chromosomes.
    add("--result-file", dest="_result_file", metavar="PATH", help=argparse.SUPPRESS)
    add("--parent-run", dest="_parent_run", metavar="ID", help=argparse.SUPPRESS)
    add("--root-run", dest="_root_run", metavar="ID", help=argparse.SUPPRESS)
    add("--run-step", dest="_run_step", metavar="STEP", help=argparse.SUPPRESS)
    add(
        "--no-accession-names",
        dest="_no_accession_names",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    add("--read-scope", dest="_read_scope", metavar="JSON", help=argparse.SUPPRESS)
    add(
        "--parent-pid",
        type=int,
        help="Parent Process ID to monitor. If the parent dies, this process will exit.",
    )
    if hidden:
        # Hyphenated names (--tmp-dir) are left out: help wrapping would split
        # them, and raw-text formatters wouldn't wrap a long line at all.
        flags = [
            "/".join(sorted(action.option_strings, key=len))
            for action in group._group_actions
            if "-" not in max(action.option_strings, key=len)[2:]
        ]
        group.description = textwrap.fill(
            f"{', '.join(flags)} and the other global options are accepted "
            "before or after the command; 'wgsextract --help' lists them all.",
            width=76,
        )


def _online_only_approval_path(value: str) -> str:
    from wgsextract_cli.core.online_only import reference_approval_path
    from wgsextract_cli.core.paths import expand_path
    from wgsextract_cli.core.utils import UsageError

    try:
        return str(reference_approval_path(expand_path(value)))
    except UsageError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _thread_count_arg(value: str) -> int | None:
    try:
        return parse_thread_count(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def _nested_leaf_rows(
    prefix: str, value: Mapping[str, Any]
) -> Iterator[tuple[str, object]]:
    for subkey, subval in value.items():
        dotted = f"{prefix}.{subkey}"
        if isinstance(subval, Mapping):
            yield from _nested_leaf_rows(dotted, subval)
        else:
            yield dotted, subval


def _origin_for_key(
    key: str,
    current_val: object,
    origins: Mapping[str, Path],
    layer_order: Mapping[Path, int],
) -> str:
    if current_val is None:
        return "default"
    if isinstance(current_val, Mapping):
        contributing: list[Path] = []
        seen: set[Path] = set()
        for leaf_key, _ in _nested_leaf_rows(key, current_val):
            leaf_origin = origins.get(leaf_key)
            if leaf_origin is not None and leaf_origin not in seen:
                seen.add(leaf_origin)
                contributing.append(leaf_origin)
        if not contributing and key in origins:
            contributing.append(origins[key])
        if contributing:
            contributing.sort(key=lambda path: layer_order.get(path, len(layer_order)))
            return " -> ".join(str(path) for path in contributing)
        return "(in-memory)"
    if key in origins:
        return str(origins[key])
    return "(in-memory)"


def run_config(args: argparse.Namespace) -> None:
    show_origin = bool(getattr(args, "show_origin", False))
    config_path = get_config_path()
    print(f"Config Directory: {config_path.parent}")
    print(f"Config File:      {config_path}")
    existing_layers = [path for path in config_layer_paths() if path.is_file()]
    if (show_origin or len(existing_layers) > 1) and existing_layers:
        print("Config Layers:    " + " -> ".join(str(path) for path in existing_layers))

    print("\nConfiguration Settings:")
    if show_origin:
        origins = setting_origins()
        layer_order = {path: index for index, path in enumerate(existing_layers)}
        print(f"{'Variable':<20} {'Value':<30} {'Status':<15} {'Origin'}")
        print("-" * 85)
    else:
        origins = {}
        layer_order = {}
        print(f"{'Variable':<20} {'Value':<30} {'Status'}")
        print("-" * 65)

    for key, default, current_val in configuration_rows(settings):
        if current_val is not None:
            status = "[SET]"
            val_str = _display_config_value(key, current_val)
        else:
            status = "[DEFAULT/UNSET]"
            val_str = _display_config_value(key, default)

        if show_origin:
            origin = _origin_for_key(key, current_val, origins, layer_order)
            print(f"{key:<20} {val_str:<30} {status:<15} {origin}")
            if isinstance(current_val, Mapping):
                for leaf_key, leaf_val in _nested_leaf_rows(key, current_val):
                    leaf_val_str = _display_config_value(leaf_key, leaf_val)
                    leaf_origin = _origin_for_key(
                        leaf_key, leaf_val, origins, layer_order
                    )
                    print(
                        f"{leaf_key:<20} {leaf_val_str:<30} {'[SET]':<15} {leaf_origin}"
                    )
        else:
            print(f"{key:<20} {val_str:<30} {status}")

    if not config_path.exists():
        bootstrap_default_config(config_path)


def _display_config_value(key: str, value: object) -> str:
    if value is None:
        return "None"
    sensitive_markers = ("token", "secret", "credential", "password", "key")
    if any(marker in key.lower() for marker in sensitive_markers):
        return "<redacted>"
    return str(value)


def bootstrap_default_config(config_path: Path) -> None:
    from wgsextract_cli.core._interruptible_pipe import prompt
    from wgsextract_cli.core.users_workspace import write_initial_config

    print("\nConfig file does not exist yet.")
    try:
        interactive = sys.stdin.isatty()
    except (AttributeError, OSError, ValueError):
        interactive = False
    if not interactive:
        print(
            f"Create {config_path} with your settings, or rerun 'wgsextract config' in a terminal."
        )
        return
    try:
        answer = prompt("Would you like to bootstrap a default config.toml? [y/N]: ")
        if answer.strip().lower() != "y":
            print("\nSkipping bootstrap.")
        else:
            from wgsextract_cli.core.settings_schema import default_config_template

            if write_initial_config(config_path, default_config_template()):
                print(f"\n✅ Created default config at {config_path}")
                print("You can now edit this file to persist your settings.")
            else:
                print(f"\n{config_path} was created meanwhile; leaving it as it is.")
    except (EOFError, KeyboardInterrupt):
        print("\nBootstrap cancelled.")


def parse_args(
    parser: argparse.ArgumentParser,
    base_parser: argparse.ArgumentParser,
    argv: Sequence[str] | None = None,
) -> tuple[argparse.Namespace, set[str]]:
    """Parse argv; also return the destinations the user typed (not defaults).

    base_parser is accepted for compatibility; every parser is consulted.
    """
    arg_list = list(argv) if argv is not None else sys.argv[1:]
    args = parser.parse_args(arg_list)

    # Parsed again with every default suppressed, the namespace holds only what
    # the user typed, in any spelling argparse accepts. Global options are
    # accepted at every level (`wgsextract --input X inspect ...`, `wgsextract qc
    # --input X coverage --quick`), so a subparser's default must not hide a
    # value given above it; occurrences that disagree are a usage error.
    with _defaults_suppressed(parser) as subcommand_dests:
        typed = vars(parser.parse_args(arg_list))
    explicit_dests = set(typed) - subcommand_dests
    for dest in explicit_dests:
        setattr(args, dest, typed[dest])

    # Commands read this to tell user-supplied options from config defaults.
    args._explicit_dests = set(explicit_dests)
    if (post_parse := getattr(args, "_post_parse", None)) is not None:
        post_parse(args, parser)
    return args, explicit_dests


@contextmanager
def _defaults_suppressed(parser: argparse.ArgumentParser) -> Iterator[set[str]]:
    """Suppress every default of parser and its subparsers; yield the
    destinations that name a chosen subcommand."""
    saved_defaults: dict[argparse.Action, Any] = {}
    saved_parser_defaults: list[tuple[argparse.ArgumentParser, dict[str, Any]]] = []
    subcommand_dests: set[str] = set()
    pending = [parser]
    while pending:
        current = pending.pop()
        if any(current is seen for seen, _defaults in saved_parser_defaults):
            continue  # a subcommand alias
        saved_parser_defaults.append((current, current._defaults))
        current._defaults = {}
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                subcommand_dests.add(action.dest)
                pending.extend(action.choices.values())
            if action not in saved_defaults:
                saved_defaults[action] = action.default
                action.default = argparse.SUPPRESS
    try:
        yield subcommand_dests
    finally:
        for action, default in saved_defaults.items():
            action.default = default
        for current, defaults in saved_parser_defaults:
            current._defaults = defaults
