"""The base image: each validator is pinned, and the README names its version."""

from __future__ import annotations

import re
from pathlib import Path

IMAGE_DIR = Path(__file__).resolve().parents[1]
DOCKERFILE = IMAGE_DIR / "Dockerfile"
README = IMAGE_DIR / "README.md"
# The validator and the build argument that pins it.
TOOLS = {
    "pytest": "PYTEST_VERSION",
    "yamllint": "YAMLLINT_VERSION",
    "helm": "HELM_VERSION",
    "kustomize": "KUSTOMIZE_VERSION",
    "kubeconform": "KUBECONFORM_VERSION",
}
PIN = re.compile(r"^ARG (\w+_VERSION)=(\S+)$", re.MULTILINE)


def pins() -> dict[str, str]:
    return dict(PIN.findall(DOCKERFILE.read_text()))


def test_the_image_pins_every_validator() -> None:
    found = pins()
    for tool, argument in TOOLS.items():
        assert argument in found, f"{tool} has no pinned version"
        assert re.fullmatch(r"\d+\.\d+\.\d+", found[argument]), argument


def test_the_image_holds_the_kubeconform_schemas() -> None:
    """kubeconform downloads a schema by default, so the schemas are in the image."""
    text = DOCKERFILE.read_text()
    version = pins()["KUBERNETES_SCHEMA_VERSION"]
    assert "ENV KUBECONFORM_SCHEMAS=/opt/kubeconform/schemas" in text
    assert f"Kubernetes {version}" in README.read_text()


def test_the_readme_names_the_version_of_every_validator() -> None:
    found = pins()
    readme = README.read_text()
    for tool, argument in TOOLS.items():
        assert f"| `{tool}` | {found[argument]} |" in readme
