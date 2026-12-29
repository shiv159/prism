"""Read and freeze opt-in numerical parameters in trusted strategy source."""
import ast
import math


def declaration(source):
    for node in ast.parse(source).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "PARAMS"):
            values = ast.literal_eval(node.value)
            if (not isinstance(values, dict) or any(
                not isinstance(k, str) or type(v) not in (int, float) or not math.isfinite(v)
                for k, v in values.items()
            )):
                raise ValueError("PARAMS must declare named finite numeric values")
            return node, values
    return None, {}


def freeze(source, overrides):
    if not overrides:
        return source
    node, values = declaration(source)
    if overrides.keys() - values.keys():
        raise ValueError("Unknown Python strategy parameter")
    for key, value in overrides.items():
        if isinstance(value, bool) or type(value) not in (int, float) or not math.isfinite(value) or (type(values[key]) is int and int(value) != value):
            raise ValueError(f"Invalid numeric value for {key}")
        values[key] = type(values[key])(value)
    lines = source.splitlines(keepends=True)
    lines[node.lineno - 1:node.end_lineno] = [f"PARAMS = {values!r}\n"]
    return "".join(lines)
