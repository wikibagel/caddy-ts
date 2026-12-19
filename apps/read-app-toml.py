#!/usr/bin/env python3
"""Emit shell assignments from an app.toml, for deploy.sh to eval.

    eval "$(python3 read-app-toml.py myapp/app.toml)"

TOML keys are lowercase; the shell variables are the same names uppercased.
List-valued keys become bash arrays so that a value containing a space stays
one value — the old space-separated strings could not express that.

This replaced `source app.conf`. Sourcing meant a config file could run
arbitrary commands during a deploy; this reads data and nothing else. It also
rejects unknown keys, which sourcing silently accepted, so a typo is an error
instead of a setting that quietly does nothing.
"""
import sys
import shlex
import tomllib

LIST_KEYS = {"EXTRA_IMAGES", "SECRETS_ENV", "CONFIG_FILES", "EXTRA_DIRS",
             "DIRECT_PORTS"}

KNOWN = {
    "APP_NAME", "IMAGE_SOURCE", "IMAGE", "IMAGE_TAG", "EXTRA_IMAGES",
    "SOURCE_TARBALL", "SOURCE_SHA256", "PATCH_DOCKERFILE", "ROUTE_NAME",
    "BACKEND_PORT", "HTTPS_PORT", "STRIP_PREFIX", "HOST_HEADER", "SECRETS_ENV",
    "CONFIG_FILES", "EXTRA_DIRS", "START_TIMEOUT", "DIRECT_PORTS",
    "DIRECT_BIND",
}


def scalar(v):
    """Render one TOML scalar the way the shell expects to read it."""
    if isinstance(v, bool):
        # deploy.sh compares against the strings "true"/"false".
        return "true" if v else "false"
    return str(v)


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: read-app-toml.py <app.toml>")
    path = sys.argv[1]

    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        sys.exit(f"{path}: no such file")
    except tomllib.TOMLDecodeError as e:
        sys.exit(f"{path}: invalid TOML: {e}")

    out = []
    for key, value in data.items():
        name = key.upper()
        if name not in KNOWN:
            sys.exit(f"{path}: unknown key '{key}'. Known keys: "
                     + ", ".join(sorted(k.lower() for k in KNOWN)))
        if isinstance(value, dict):
            sys.exit(f"{path}: table [{key}] is not supported; use plain keys")

        if name in LIST_KEYS:
            # Tolerate a bare string where a list belongs.
            items = value if isinstance(value, list) else [value]
            if any(isinstance(x, (list, dict)) for x in items):
                sys.exit(f"{path}: '{key}' must be a flat list of values")
            rendered = " ".join(shlex.quote(scalar(x)) for x in items)
            out.append(f"{name}=({rendered})")
        else:
            if isinstance(value, list):
                sys.exit(f"{path}: '{key}' must be a single value, not a list")
            out.append(f"{name}={shlex.quote(scalar(value))}")

    print("\n".join(out))


if __name__ == "__main__":
    main()
