"""Wire documents for public-data download offers and receipts."""

from typing import Literal, TypedDict


class OfflineRerun(TypedDict):
    kind: Literal["offline"]


class DownloadRerunRequired(TypedDict):
    kind: Literal["public-download"]
    plan: str
    origins: list[str]
    files: list[str]
    folders: list[str]
    download_bytes: int | None


class DownloadRerun(DownloadRerunRequired, total=False):
    licences: list[str]


class PublicDownloadTargetRequired(TypedDict):
    kind: Literal["analysis", "resource", "reference"]
    id: str
    label: str


class PublicDownloadTarget(PublicDownloadTargetRequired, total=False):
    options: dict[str, str | bool]


class ReferenceDownload(TypedDict):
    code: str
    library: str
