"""Ancestry chip inputs import the task-owned microarray template helper."""


def test_ancestry_microarray_imports_task_owned_template_roots() -> None:
    from wgsextract_cli.commands.ancestry._ancestry_microarray import _template_roots
    from wgsextract_cli.commands.microarray.compare import (
        _template_roots as task_template_roots,
    )

    assert _template_roots is task_template_roots
