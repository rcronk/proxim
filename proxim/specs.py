"""Component specs and the spec library (LIB-1..LIB-5).

A spec is a named, reviewable parameter set for a component type, with
provenance (where the numbers came from). Specs live as YAML files in the
built-in library and in a user directory, and may extend one another.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml

from . import yamlio
from pydantic import BaseModel, Field, ValidationError, model_validator

from .components.base import Component, Param, registry, resolve_value
from .errors import ProximError, ModelError

STEP_TYPE = "Step"
_STEP_PARAMS = {"duration": Param("time"), "attrs": Param(kind="dict"), "kind": Param(kind="string"),
                "failure": Param("dimensionless", description="probability that the step fails its job")}


class SpecError(ProximError, ValueError):
    """Invalid spec or unknown library entry."""


class Provenance(BaseModel):
    source: Literal["datasheet", "measurement", "estimate"]
    url: str | None = None
    measurement_id: str | None = None
    date: str | None = None
    author: str | None = None
    notes: str | None = None

    def __init__(self, **data):
        try:
            super().__init__(**data)
        except ValidationError as e:
            raise SpecError(str(e)) from None


class Spec(BaseModel):
    name: str
    type: str
    fidelity: str | None = None
    description: str = ""
    extends: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    models: dict[str, dict[str, Any]] | None = None
    tags: list[str] = Field(default_factory=list)
    provenance: Provenance

    def __init__(self, **data):
        try:
            super().__init__(**data)
        except ValidationError as e:
            raise SpecError(str(e)) from None

    @model_validator(mode="after")
    def _check(self):
        if "/" not in self.name and not self.name:
            raise SpecError("spec name must be non-empty")
        if self.type == STEP_TYPE:
            specs = _STEP_PARAMS
        else:
            try:
                cls = registry.get(self.type, self.fidelity)
            except ModelError as e:
                raise SpecError(str(e)) from None
            specs = dict(cls.params)
        for fid, params in [(None, self.params)] + list((self.models or {}).items()):
            for k, v in params.items():
                if k not in specs:
                    raise SpecError(f"spec {self.name!r}: unknown parameter {k!r} for type {self.type!r}; "
                                    f"known: {sorted(specs)}")
                try:
                    resolve_value(specs[k], v, self.name, k)
                except ModelError as e:
                    raise SpecError(str(e)) from None
        return self

    def params_for(self, fidelity: str | None = None) -> dict[str, Any]:
        merged = dict(self.params)
        if self.models:
            fid = fidelity or self.fidelity or "statistical"
            merged.update(self.models.get(fid, {}))
        return merged

    def instantiate(self, name: str, fidelity: str | None = None, **overrides) -> Component:
        if self.type == STEP_TYPE:
            raise SpecError(f"spec {self.name!r} is a Step spec; use it inside a Pipeline, not as a component")
        if self.extends:
            raise SpecError(f"spec {self.name!r} extends {self.extends!r}; resolve it through a Library first")
        fid = fidelity or self.fidelity
        cls = registry.get(self.type, fid)
        params = {**self.params_for(fid), **overrides}
        kwargs: dict[str, Any] = {}
        if fid is not None:
            kwargs["fidelity"] = fid
        try:
            comp = cls(name, **kwargs, **params)
        except ModelError as e:
            raise SpecError(f"spec {self.name!r}: {e}") from None
        comp.spec_name = self.name
        comp.spec_overrides = dict(overrides)
        return comp

    def to_dict(self) -> dict[str, Any]:
        d = self.model_dump(exclude_none=True)
        if not d.get("tags"):
            d.pop("tags", None)
        if not d.get("description"):
            d.pop("description", None)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Spec":
        if not isinstance(d, dict):
            raise SpecError("spec must be a mapping")
        return cls(**d)

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.to_dict(), sort_keys=False, default_flow_style=None)

    @classmethod
    def from_yaml(cls, text: str) -> "Spec":
        try:
            return cls.from_dict(yamlio.load(text))
        except yaml.YAMLError as e:
            raise SpecError(f"invalid YAML: {e}") from None

    def save(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(self.to_yaml(), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "Spec":
        return cls.from_yaml(Path(path).read_text(encoding="utf-8"))


BUILTIN_DIR = Path(__file__).parent / "library" / "data"


def default_user_dir() -> Path:
    env = os.environ.get("PROXIM_LIBRARY")
    return Path(env) if env else Path.home() / ".proxim" / "library"


class Library:
    def __init__(self, user_dir: str | Path | None = None, include_builtin: bool = True, extra_dirs: list | None = None):
        self.user_dir = Path(user_dir) if user_dir is not None else default_user_dir()
        self.dirs: list[Path] = []
        if include_builtin:
            self.dirs.append(BUILTIN_DIR)
        self.dirs.extend(Path(d) for d in (extra_dirs or []))
        self.dirs.append(self.user_dir)
        self._specs: dict[str, Spec] = {}
        self._paths: dict[str, Path] = {}
        self.reload()

    def reload(self) -> None:
        self._specs = {}
        self._paths = {}
        for d in self.dirs:
            if not d.exists():
                continue
            for p in sorted(d.rglob("*.yaml")) + sorted(d.rglob("*.yml")):
                try:
                    spec = Spec.load(p)
                except SpecError as e:
                    raise SpecError(f"{p}: {e}") from None
                self._specs[spec.name] = spec
                self._paths[spec.name] = p

    def names(self) -> list[str]:
        return sorted(self._specs)

    def get(self, name: str) -> Spec:
        spec = self._specs.get(name)
        if spec is None:
            raise SpecError(f"no spec named {name!r} in library; known: {self.names()[:20]}")
        return spec

    def path(self, name: str) -> Path | None:
        return self._paths.get(name)

    def resolve(self, name: str) -> Spec:
        """Return the spec with its `extends` chain merged in."""
        spec = self.get(name)
        chain = [spec]
        seen = {name}
        while chain[-1].extends:
            parent_name = chain[-1].extends
            if parent_name in seen:
                raise SpecError(f"spec {name!r}: circular extends chain")
            seen.add(parent_name)
            chain.append(self.get(parent_name))
        if len(chain) == 1:
            return spec
        merged_params: dict[str, Any] = {}
        merged_models: dict[str, dict[str, Any]] = {}
        tags: list[str] = []
        for s in reversed(chain):
            merged_params.update(s.params)
            for fid, p in (s.models or {}).items():
                merged_models.setdefault(fid, {}).update(p)
            for t in s.tags:
                if t not in tags:
                    tags.append(t)
        d = spec.to_dict()
        d.pop("extends", None)
        d["params"] = merged_params
        if merged_models:
            d["models"] = merged_models
        d["tags"] = tags
        d.setdefault("type", chain[-1].type)
        return Spec.from_dict(d)

    def list(self, type: str | None = None, tag: str | None = None, prefix: str | None = None) -> list[Spec]:
        out = []
        for n in self.names():
            s = self._specs[n]
            if type and s.type != type:
                continue
            if tag and tag not in s.tags:
                continue
            if prefix and not n.startswith(prefix):
                continue
            out.append(s)
        return out

    def search(self, text: str) -> list[Spec]:
        t = text.lower()
        return [s for n, s in sorted(self._specs.items())
                if t in n.lower() or t in s.description.lower() or any(t in tag.lower() for tag in s.tags)]

    def add(self, spec: Spec, overwrite: bool = False, save: bool = True) -> Path | None:
        if spec.name in self._specs and not overwrite:
            raise SpecError(f"spec {spec.name!r} already exists (pass overwrite=True)")
        self._specs[spec.name] = spec
        if not save:
            return None
        path = self.user_dir / (spec.name + ".yaml")
        spec.save(path)
        self._paths[spec.name] = path
        return path

    def remove(self, name: str) -> None:
        self.get(name)
        p = self._paths.get(name)
        if p is not None and self.user_dir in p.parents:
            p.unlink(missing_ok=True)
        elif p is not None:
            raise SpecError(f"spec {name!r} is built in and cannot be removed")
        self._specs.pop(name, None)
        self._paths.pop(name, None)

    def instantiate(self, name: str, component_name: str, fidelity: str | None = None, **overrides) -> Component:
        return self.resolve(name).instantiate(component_name, fidelity=fidelity, **overrides)


_default: Library | None = None


def default_library() -> Library:
    global _default
    if _default is None:
        _default = Library()
    return _default


def set_default_library(lib: Library | None) -> None:
    global _default
    _default = lib
