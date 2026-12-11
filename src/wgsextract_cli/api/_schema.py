"""Public parameter schemas with command certification evidence."""

from typing import Any

from ._params import Params, parameter_schema


def json_schema(
    cls: type[Params], *, include_certification: bool = True
) -> dict[str, Any]:
    """A JSON Schema (draft 2020-12) of the parameters, for server mode and docs."""
    schema = parameter_schema(cls)
    if include_certification and (path := cls.certification_path()):
        from wgsextract_cli.commands._certification import command_certification

        certification = command_certification(path)
        schema["x-certification"] = certification.level.value
        schema["x-certification-evidence"] = certification.evidence()
    return schema
