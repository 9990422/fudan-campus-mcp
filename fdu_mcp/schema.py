"""Avoid rebuilding identical result schemas during FastMCP registration."""
from copy import deepcopy
from pydantic import BaseModel

_registered = {}


class SharedResult(BaseModel):
    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        if args or set(kwargs) != {"schema_generator"}:
            return super().model_json_schema(*args, **kwargs)
        key = (cls, kwargs["schema_generator"])
        if key not in _registered:
            _registered[key] = super().model_json_schema(**kwargs)
        return deepcopy(_registered[key])


def finish_registration():
    _registered.clear()
