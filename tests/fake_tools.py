"""Compatibility imports; import the specific fake in new tests."""

from tests.fake_tool_launchers import only_tools as only_tools
from tests.fake_tool_launchers import python_tool as python_tool
from tests.fake_tool_launchers import require_bare_name_fakes as require_bare_name_fakes
from tests.fakes.clair3 import FakeClair3 as FakeClair3
from tests.fakes.deepvariant import FakeDeepVariant as FakeDeepVariant
from tests.fakes.docker import FakeDocker as FakeDocker
from tests.fakes.gatk import FakeGatk as FakeGatk
from tests.fakes.gpu import fake_image_torch as fake_image_torch
from tests.fakes.gpu import fake_nvidia_smi as fake_nvidia_smi
from tests.fakes.gpu import set_gpus as set_gpus
from tests.fakes.parabricks import FakeParabricks as FakeParabricks
from tests.fakes.pixi import FakePixi as FakePixi
