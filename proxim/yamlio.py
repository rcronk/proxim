"""Reading YAML: as PyYAML's safe loader, except that 17:00 stays the text '17:00'.

YAML 1.1 reads an unquoted 17:00 as the base-60 number 1020, and 08:00 as text (a leading zero is not
a number), so a list of clock times came out half numbers, half text. Nothing in proxim wants base 60.
"""
from __future__ import annotations

import re

import yaml

_INT = "tag:yaml.org,2002:int"
_FLOAT = "tag:yaml.org,2002:float"


class Loader(yaml.SafeLoader):
    pass


Loader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag not in (_INT, _FLOAT)]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}
Loader.add_implicit_resolver(_INT, re.compile(
    r"""^(?:[-+]?0b[0-1_]+
        |[-+]?0[0-7_]+
        |[-+]?(?:0|[1-9][0-9_]*)
        |[-+]?0x[0-9a-fA-F_]+)$""", re.X), list("-+0123456789"))
Loader.add_implicit_resolver(_FLOAT, re.compile(
    r"""^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?
        |\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?
        |[-+]?\.(?:inf|Inf|INF)
        |\.(?:nan|NaN|NAN))$""", re.X), list("-+0123456789."))


def load(text):
    return yaml.load(text, Loader=Loader)
