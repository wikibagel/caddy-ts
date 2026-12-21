#!/usr/bin/env python3
"""
nav (navigator) - package and debug caddy-ts apps.

  nav pack NAME --run "podman run ..."    draft apps/NAME/ from a run command
  nav pack NAME --compose FILE            ...or from a compose file (uses podlet)
  nav check NAME                          lint the unit and app.toml
  nav deploy NAME [--force]               check, then apps/deploy.sh NAME
  nav status NAME                         unit state, port and recent log lines
  nav logs NAME [-f] [-n N]               the unit's journal
  nav doctor NAME [--log FILE]            plain-language hints for failures

Standard library only. `pack` needs podlet on PATH. Everything that talks to
systemd must run on the host, as your normal user.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

PROG = "nav"
ROOT = Path(__file__).resolve().parent.parent
APPS = ROOT / "apps"

# Keys apps/read-app-toml.py accepts; keep in step with architecture.md.
ALLOWED_KEYS = {
    "app_name", "image_source", "image", "image_tag", "extra_images",
    "source_tarball", "source_sha256", "patch_dockerfile", "route_name",
    "backend_port", "https_port", "strip_prefix", "host_header",
    "secrets_env", "config_files", "extra_dirs", "start_timeout",
    "direct_ports", "direct_bind",
}
SECRET_WORDS = re.compile(r"(PASS|SECRET|TOKEN|KEY|CREDENTIAL)", re.I)
SRV = "%h/srv/"


def die(msg):
    print(f"{PROG}: {msg}", file=sys.stderr)
    sys.exit(2)


def sh(*argv, env=None):
    r = subprocess.run(argv, capture_output=True, text=True, env=env)
    return r.returncode, (r.stdout + r.stderr).strip()


# ---------------------------------------------------------------- parsing

def parse_unit(text):
    """Return [(section, key, value)]; repeated keys (Volume=) stay separate."""
    section, items = "", []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        elif "=" in line:
            k, v = line.split("=", 1)
            items.append((section, k.strip(), v.strip()))
    return items


def values(items, key):
    return [v for _, k, v in items if k == key]


def host_port(spec):
    """Host port of a PublishPort= value, or None."""
    parts = spec.split("/")[0].split(":")
    try:
        if len(parts) == 3:
            return int(parts[1])
        return int(parts[0])
    except ValueError:
        return None


def namespace_owner(owner):
    """The .container file that defines container OWNER, or None."""
    for p in sorted(APPS.glob("*/*.container")):
        if p.stem == owner or owner in values(parse_unit(p.read_text()), "ContainerName"):
            return p
    return None


def dockerfile_base(path):
    """The last FROM in a Dockerfile, or None if there is no Dockerfile.

    An image_source = "local" build downloads nothing, so source_sha256 has
    nothing to pin. Its floating dependency is the base image instead.
    """
    try:
        text = path.read_text()
    except OSError:
        return None
    found = None
    for line in text.splitlines():
        line = line.strip()
        if line.upper().startswith("FROM "):
            found = line.split(None, 1)[1].split()[0]
    return found


def other_app(src, name):
    """The app that owns a %h/srv/<app>/... bind-mount source, if not this one.

    One app mounting another's directory is deliberate -- napster reads
    Downtify's library -- and changes what two of the volume lints should say:
    the owning app creates and labels that directory, and this one must not.
    """
    if not src.startswith(SRV):
        return None
    owner = src[len(SRV):].rstrip("/").split("/")[0]
    if owner and owner != name and (APPS / owner).is_dir():
        return owner
    return None


def srv_dirs(items, name):
    """Bind-mount sources under %h/srv/ that deploy.sh does not create itself."""
    made = (f"{name}/config", f"{name}/data")
    found = []
    for v in values(items, "Volume"):
        src = v.split(":")[0]
        if src.startswith(SRV):
            rel = src[len(SRV):].rstrip("/")
            if not any(rel == m or rel.startswith(m + "/") for m in made):
                found.append(rel)
    return found


# ---------------------------------------------------------------- check

def check_app(name):
    """Return [(level, message)]; level is error, warn or info."""
    f = []
    d = APPS / name
    unit_path, toml_path = d / f"{name}.container", d / "app.toml"
    if not unit_path.is_file():
        return [("error", f"missing apps/{name}/{name}.container")]
    items = parse_unit(unit_path.read_text())

    cfg = {}
    if toml_path.is_file():
        try:
            cfg = tomllib.loads(toml_path.read_text())
        except tomllib.TOMLDecodeError as e:
            f.append(("error", f"app.toml does not parse: {e}"))
        bad = sorted(set(cfg) - ALLOWED_KEYS)
        if bad:
            f.append(("error", f"app.toml has unknown key(s): {', '.join(bad)}"))
    else:
        f.append(("error", f"missing apps/{name}/app.toml"))

    # image_source decides what deploy.sh does to produce the image, and each
    # value needs a different key beside it. Catching this here keeps the
    # failure in `nav check` rather than halfway through a build.
    src = cfg.get("image_source", "source")
    if src not in ("registry", "local", "source"):
        f.append(("error", f'image_source = "{src}" is not one of '
                           f"registry, local, source"))
    elif src == "registry" and not cfg.get("image"):
        f.append(("error", 'image_source = "registry" needs image = "..."'))
    elif src == "local":
        if not cfg.get("image_tag"):
            f.append(("error", 'image_source = "local" needs image_tag = "..."'))
        if not (d / "Dockerfile").is_file():
            f.append(("error", f"image_source = \"local\" builds from "
                               f"apps/{name}/, but it has no Dockerfile"))
        if cfg.get("source_tarball"):
            f.append(("warn", 'source_tarball is ignored with '
                              'image_source = "local"'))
    elif src == "source" and not cfg.get("source_tarball"):
        f.append(("error", 'image_source = "source" needs source_tarball = "..."'))

    if not values(items, "Image"):
        f.append(("error", "no Image= in [Container]"))
    else:
        img = values(items, "Image")[0]
        ref = img.rsplit("/", 1)[-1]
        # A floating tag means an upgrade can change what runs without anyone
        # reading about it, so this is an error rather than a note. A digest is
        # the only thing that names one exact build; a version tag at least
        # names a release, hence the softer line for that case.
        if "@sha256:" in img:
            pass
        elif img.startswith("localhost/"):
            # Built here. There is no registry digest to pin to, and what needs
            # pinning depends on where the build context came from.
            if cfg.get("image_source") == "local":
                # Nothing is downloaded, so there is no tarball to hash. What
                # can change under this one is the Dockerfile's base image.
                base = dockerfile_base(d / "Dockerfile")
                if base is None:
                    pass                      # no Dockerfile: already an error
                elif "@sha256:" not in base:
                    f.append(("warn", f"Dockerfile builds FROM {base}, which is not "
                                      f"pinned to a @sha256: digest, so the base "
                                      f"image can change under you"))
            elif not cfg.get("source_sha256"):
                f.append(("warn", "image is built from source but app.toml has no "
                                  "source_sha256; the download is taken on trust. "
                                  "deploy.sh prints the hash to pin."))
        elif ":" not in ref or ref.endswith(":latest"):
            f.append(("error", f"Image={img} has no version tag (or is :latest), so "
                               f"it can change under you; pin it to a tag and a "
                               f"@sha256: digest"))
        else:
            f.append(("warn", f"Image={img} names a tag but no @sha256: digest, so "
                              f"the tag can be repointed at a different build"))
        # Several units of one app must name the same build, or a worker ends up
        # running code the app has already migrated past.
        for other in sorted(d.glob("*.container")):
            if other == unit_path:
                continue
            oimgs = values(parse_unit(other.read_text()), "Image")
            img_base = img.split("@")[0].rsplit(":", 1)[0]
            for oi in oimgs:
                if oi.split("@")[0].rsplit(":", 1)[0] == img_base and oi != img:
                    f.append(("error", f"{other.name} uses the same image as "
                                       f"{unit_path.name} but a different "
                                       f"version: {oi}"))
        # A localhost/ image is built here and exists in no registry. Without
        # Pull=never, a missing image makes systemd try to pull from a registry
        # host called "localhost", which fails with a TLS error that names
        # nothing useful instead of saying the image was never built.
        if img.startswith("localhost/") and "never" not in values(items, "Pull"):
            f.append(("error", f"Image={img} is built locally but Pull=never is "
                               f"not set; a missing image will fail as a "
                               f"registry lookup for \"localhost\" instead"))

    ports = values(items, "PublishPort")
    network = (values(items, "Network") or [""])[0]
    if network.startswith("container:"):
        # The namespace's owner publishes the ports; this unit cannot.
        owner = network.split(":", 1)[1]
        if ports:
            f.append(("error", f"PublishPort= with Network={network}: Podman rejects "
                               f"it; publish the port on {owner}'s unit instead"))
        src = namespace_owner(owner)
        if src is None:
            f.append(("error", f"Network={network}, but no apps/*/{owner}.container "
                               f"or ContainerName={owner} defines it"))
        else:
            ports = values(parse_unit(src.read_text()), "PublishPort")
            if not ports:
                f.append(("error", f"{src.relative_to(APPS)} publishes no port: "
                                   f"the route has nothing to reach"))
    elif network == "host":
        # No PublishPort to confine it: the app's own bind address must.
        if ports:
            f.append(("warn", "PublishPort= is ignored with Network=host"))
        ports = []
        f.append(("warn", "Network=host: make sure the app binds 127.0.0.1 itself, "
                          "since nothing else keeps it off the tailnet"))
    elif not ports:
        f.append(("error", "no PublishPort=: the route has nothing to reach"))
    # direct_ports names the host ports this app serves itself, unproxied,
    # because Caddy cannot carry their protocol. They are reachable on the
    # tailnet; ufw's tailscale0 rule is what keeps them off every other
    # interface, so each one is reported rather than passing silently.
    direct = {int(x) for x in cfg.get("direct_ports", []) if str(x).isdigit()}
    for p in ports:
        if p.startswith("127.0.0.1:"):
            continue
        if host_port(p) in direct:
            f.append(("info", f"PublishPort={p} is reachable on the tailnet, "
                              f"by direct_ports; Caddy does not proxy it"))
        else:
            f.append(("error", f"PublishPort={p} is not loopback-only; "
                               f"use 127.0.0.1:<port>:<port>, or name the host "
                               f"port in direct_ports if it cannot be proxied"))
    hosts = {host_port(p) for p in ports} - {None}
    # Not `for d in ...`: d is the app directory, and the quadlet dry-run at the
    # end of this function passes it as QUADLET_UNIT_DIRS.
    for unpublished in sorted(direct - hosts):
        f.append(("error", f"direct_ports lists {unpublished}, which no "
                           f"PublishPort= publishes; it grants nothing"))
    bind = cfg.get("direct_bind", "")
    if bind and bind != "tailscale4":
        f.append(("error", f"direct_bind must be \"tailscale4\" or absent, "
                           f"not {bind!r}"))
    elif bind and not direct:
        f.append(("error", "direct_bind is set but direct_ports is empty, so it "
                           "narrows nothing"))
    elif direct and not bind:
        f.append(("info", "direct_ports without direct_bind: ufw's tailscale0 rule "
                          "is the only thing keeping these ports off the LAN. "
                          "direct_bind = \"tailscale4\" publishes them on the "
                          "tailnet address instead (IPv4 only)."))
    if direct and cfg.get("backend_port") in direct and cfg.get("route_name"):
        f.append(("warn", f"backend_port={cfg.get('backend_port')} is in "
                          f"direct_ports while route_name is set, so the same "
                          f"port is both proxied and served directly"))
    if cfg and hosts and cfg.get("backend_port") not in hosts:
        f.append(("error", f"app.toml backend_port={cfg.get('backend_port')} "
                           f"matches no PublishPort host port ({sorted(hosts)})"))

    for e in values(items, "Environment"):
        key, _, val = e.partition("=")
        if val and SECRET_WORDS.search(key):
            f.append(("warn", f"Environment={key}=... looks like a secret; "
                              f"use secrets_env in app.toml instead"))

    extra = set(cfg.get("extra_dirs", []))
    for v in values(items, "Volume"):
        parts = v.split(":")
        src = parts[0]
        if not (src.startswith("/") or src.startswith("%h") or src.startswith("~")):
            continue  # a named volume
        opts = parts[2].split(",") if len(parts) > 2 else []
        owner = other_app(src, name)
        if "Z" not in opts and "z" not in opts:
            if owner and "ro" in opts:
                f.append(("info", f"Volume={v} has no :Z label, which is right: "
                                  f"{owner} owns that directory and labels it"))
            else:
                f.append(("warn", f"Volume={v} has no :Z label"))
        if not src.startswith(SRV):
            f.append(("warn", f"Volume source {src} is outside %h/srv/"))
    for rel in srv_dirs(items, name):
        owner = other_app(SRV + rel, name)
        if owner:
            if rel in extra:
                f.append(("warn", f"extra_dirs creates {SRV}{rel}, which belongs to "
                                  f"{owner}; an empty one would hide that {owner} "
                                  f"is not deployed"))
            else:
                f.append(("info", f"bind-mount source {SRV}{rel} belongs to {owner} "
                                  f"and is deliberately not created here; the unit "
                                  f"fails if {owner} is not deployed"))
        elif rel not in extra:
            f.append(("error", f"bind-mount source {SRV}{rel} is not in extra_dirs; "
                               f"Podman will not create it"))

    if not values(items, "UserNS"):
        f.append(("info", "no UserNS=; add keep-id if the app writes to bind mounts "
                          "you want to own"))

    # Container hardening. Under rootless Podman an escape lands as your login
    # user, so these are the cheap limits on what the process inside can do
    # before that question even arises. None of them is right for every image,
    # which is why only the first is a warning.
    if "true" not in [v.lower() for v in values(items, "NoNewPrivileges")]:
        f.append(("warn", "no NoNewPrivileges=true; nothing in a container should "
                          "need to gain privileges, and dropping them (gosu, "
                          "su-exec) still works with it set"))
    if not any(v.lower() == "all" for v in values(items, "DropCapability")):
        f.append(("info", "no DropCapability=ALL; add it unless the entrypoint "
                          "starts as root and drops privileges itself, which "
                          "needs CHOWN, SETUID, SETGID and DAC_OVERRIDE"))
    if "true" not in [v.lower() for v in values(items, "ReadOnly")]:
        f.append(("info", "no ReadOnly=true; worth trying for an app that writes "
                          "only to its volumes, with ReadOnlyTmpfs=true beside it"))

    restart = values(items, "Restart")
    if not restart:
        f.append(("warn", "no Restart=; add Restart=on-failure"))
    if not values(items, "TimeoutStartSec"):
        f.append(("info", "no TimeoutStartSec=; a slow first pull may time out"))
    if any("network-online.target" in v for v in values(items, "After")):
        f.append(("warn", "After=network-online.target does nothing in a user unit"))
    if not values(items, "WantedBy"):
        f.append(("warn", "no [Install] WantedBy=default.target; it will not start at login"))

    # Optional: let Quadlet itself validate the file.
    exe = next((p for p in ("/usr/libexec/podman/quadlet", "/usr/lib/podman/quadlet")
                if os.access(p, os.X_OK)), None)
    if exe:
        env = dict(os.environ, QUADLET_UNIT_DIRS=str(d))
        rc, out = sh(exe, "-dryrun", "-user", env=env)
        if rc != 0:
            f.append(("error", "quadlet dry-run failed: " + out.splitlines()[-1]
                      if out else "quadlet dry-run failed"))
    return f


def report(findings):
    order = {"error": 0, "warn": 1, "info": 2}
    for level, msg in sorted(findings, key=lambda x: order[x[0]]):
        print(f"  {level.upper():<5}  {msg}")
    errors = sum(1 for lv, _ in findings if lv == "error")
    warns = sum(1 for lv, _ in findings if lv == "warn")
    print(f"{errors} error(s), {warns} warning(s)")
    return 1 if errors else 0


# ---------------------------------------------------------------- pack

def cmd_pack(a):
    if not shutil.which("podlet"):
        die("podlet not found. Install it with `cargo install podlet`, or take a "
            "release binary from https://github.com/containers/podlet")
    d = APPS / a.name
    unit_path, toml_path = d / f"{a.name}.container", d / "app.toml"
    if (unit_path.exists() or toml_path.exists()) and not a.force:
        die(f"apps/{a.name}/ already has files; use --force to overwrite")

    if a.run:
        argv = shlex.split(a.run)
        while argv and argv[0] in ("sudo", "docker", "podman"):
            argv.pop(0)
        if argv and argv[0] == "run":
            argv.pop(0)
        cmd = ["podlet", "-n", a.name, "podman", "run", *argv]
    else:
        cmd = ["podlet", "-n", a.name, "compose", a.compose]
    rc, out = sh(*cmd)
    if rc != 0:
        die(f"podlet failed:\n{out}")
    if out.count("[Container]") > 1:
        print("note: the input defines several containers; split them into "
              "separate apps or keep the one you need")

    items = parse_unit(out)
    image = (values(items, "Image") or [""])[0]
    hosts = sorted({host_port(p) for p in values(items, "PublishPort")} - {None})
    lines = [f"app_name = {json.dumps(a.name)}", 'image_source = "registry"']
    if image:
        lines.append(f"image = {json.dumps(image)}")
    lines.append(f"route_name = {json.dumps(a.name)}")
    if hosts:
        lines.append(f"backend_port = {hosts[0]}")
    else:
        lines.append("# TODO backend_port = <loopback port the app listens on>")
    if a.https_port:
        lines.append(f"https_port = {a.https_port}")
    else:
        lines.append("strip_prefix = true")
    lines.append("start_timeout = 180")
    dirs = srv_dirs(items, a.name)
    if dirs:
        lines.append(f"extra_dirs = {json.dumps(dirs)}")

    d.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(out + "\n")
    toml_path.write_text("\n".join(lines) + "\n")
    print(f"wrote apps/{a.name}/{a.name}.container and app.toml (drafts)")
    print("checking the draft:")
    report(check_app(a.name))
    print(f"edit both files, then: {PROG} check {a.name} && {PROG} deploy {a.name}")


def cmd_check(a):
    sys.exit(report(check_app(a.name)))


def cmd_deploy(a):
    findings = check_app(a.name)
    if report(findings) and not a.force:
        die("fix the errors above, or pass --force")
    sys.exit(subprocess.call(["bash", str(APPS / "deploy.sh"), a.name]))


# ---------------------------------------------------------------- live state

def need_systemd():
    if not shutil.which("systemctl"):
        die("systemctl not found; run this on the host")


def backend_port(name):
    try:
        cfg = tomllib.loads((APPS / name / "app.toml").read_text())
        return cfg.get("backend_port")
    except (OSError, tomllib.TOMLDecodeError):
        return None


def direct_ports(name):
    """Host ports an app serves itself, from its app.toml. Empty on any error."""
    try:
        cfg = tomllib.loads((APPS / name / "app.toml").read_text())
        return [int(x) for x in cfg.get("direct_ports", []) if str(x).isdigit()]
    except (OSError, tomllib.TOMLDecodeError):
        return []


def listening(port):
    """True if anything on the host listens on this TCP port, any address.

    Unlike port_answers() this does not connect: a direct_ports app speaks its
    own protocol, which may not tolerate an empty connection, and it is not
    bound to loopback for us to reach anyway.
    """
    rc, out = sh("ss", "-tln")
    return rc == 0 and bool(re.search(rf":{int(port)}\b", out))


def port_answers(port):
    try:
        socket.create_connection(("127.0.0.1", int(port)), timeout=2).close()
        return True
    except (OSError, TypeError, ValueError):
        return False


def unit_state(name):
    rc, out = sh("systemctl", "--user", "show", f"{name}.service",
                 "-p", "ActiveState", "-p", "SubState", "-p", "Result",
                 "-p", "NRestarts")
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def journal(name, n):
    return sh("journalctl", "--user", "-u", f"{name}.service",
              "-n", str(n), "--no-pager", "-o", "cat")[1]


def cmd_status(a):
    need_systemd()
    st = unit_state(a.name)
    if not st:
        die("could not read the unit state; is the user systemd session reachable?")
    print(f"unit    {st.get('ActiveState', '?')} ({st.get('SubState', '?')}), "
          f"restarts: {st.get('NRestarts', '?')}, result: {st.get('Result', '?')}")
    port = backend_port(a.name)
    if port:
        print(f"port    {port} {'answers' if port_answers(port) else 'is not answering'}")
    print("recent log lines:")
    print(journal(a.name, 15))


def cmd_logs(a):
    need_systemd()
    argv = ["journalctl", "--user", "-u", f"{a.name}.service", "-n", str(a.n)]
    if a.follow:
        argv.append("-f")
    os.execvp(argv[0], argv)


# ---------------------------------------------------------------- doctor

# (pattern, hint). Match platform wording, never app names.
RULES = [
    (r"exec[^\n]*: *operation not permitted|exec container process[^\n]*"
     r"operation not permitted",
     "The entrypoint could not exec a binary that carries file capabilities. "
     "The kernel refuses that when they are outside the bounding set, so "
     "DropCapability=ALL causes it and the error reads like a missing binary "
     "(exit 126). Add back the one it needs with AddCapability=, as "
     "pixelfed.container does for NET_BIND_SERVICE."),
    (r"(statfs|lstat) .*no such file or directory",
     "A bind-mount folder does not exist on the host and Podman will not create "
     "it. Add it to extra_dirs in app.toml (or mkdir it), then redeploy."),
    (r"read-only file ?system|readonly file ?system",
     "Something in the container tried to write outside its volumes and "
     "ReadOnly=true made the image tree read-only. Either mount the path it "
     "wants as a Volume= under %h/srv/{name}/, or take ReadOnly=true out of "
     "the unit."),
    (r"(gosu|su-exec|setgid|setuid|setgroups|chown|chmod)[^\n]{0,80}"
     r"operation not permitted|"
     r"operation not permitted[^\n]{0,80}(setgid|setuid|chown|chmod)",
     "The entrypoint could not drop privileges or fix ownership, which needs "
     "CHOWN, SETUID, SETGID and DAC_OVERRIDE. DropCapability=ALL takes those "
     "away. Remove it from this unit for an image that starts as root and "
     "drops privileges itself, and say so in a comment."),
    (r"cannot assign requested address|address not available",
     "A PublishPort= names a host address this machine does not have. With "
     "direct_bind set, deploy.sh wrote this node's tailnet address into the "
     "installed unit, and the node's address has changed since. Redeploy to "
     "re-read it: nav deploy {name}"),
    (r"permission denied",
     "A file or folder is not accessible. Check UserNS=keep-id (or the "
     "container's user), who owns the host folder, and the :Z label on Volume=."),
    (r"address already in use|port is already allocated|bind: .*in use",
     "The host port is taken. Another unit or program publishes it. Change "
     "PublishPort and backend_port, or find the owner with: ss -ltnp"),
    (r"start operation timed out|timed out waiting|timeout was reached",
     "systemd gave up waiting. A first pull or build can be slow: raise "
     "TimeoutStartSec= in the unit and start_timeout in app.toml."),
    (r"exec format error",
     "The image was built for a different CPU architecture. Look for a tag "
     "that matches this machine (amd64 or arm64)."),
    (r"manifest unknown|unable to pull|pull access denied|"
     r"requested access to the resource is denied|image not known|"
     r"repository does not exist",
     "The image could not be pulled. Check the Image= name and tag, and "
     "whether it needs a registry login."),
    (r"newuidmap|newgidmap|not enough ids|insufficient ids|no subuid",
     "Rootless user-namespace mapping failed. Check that your user has ranges "
     "in /etc/subuid and /etc/subgid, then run: podman system migrate"),
    (r"unresolvable CDI devices",
     "Podman has no GPU device spec it can read for AddDevice=. Run "
     "`nvidia-ctk cdi list`: if it lists no GPU, install the NVIDIA Container "
     "Toolkit. If it does, the spec is too new for Podman 4.x: put "
     "NVIDIA_CTK_CDI_GENERATE_FEATURE_FLAGS=no-additional-gids-for-device-nodes "
     "in /etc/nvidia-container-toolkit/nvidia-cdi-refresh.env, delete any "
     "/etc/cdi/nvidia.yaml, and run: sudo systemctl restart nvidia-cdi-refresh"),
    (r"no space left on device",
     "The disk is full. Check df -h and podman system df; podman image prune "
     "can free space."),
    (r"start request repeated too quickly|start-limit-hit",
     "The unit crashed repeatedly and systemd stopped retrying. Read the log "
     "lines above the first failure, then: systemctl --user reset-failed {name}.service"),
    (r"container name .* is already in use",
     "A container with this name already exists, often left by a manual "
     "podman run. Remove it with: podman rm -f {name}"),
    (r"unsupported key|invalid key|unknown key",
     "Quadlet does not recognize an option in the .container file. Check the "
     "spelling against podman-container.unit(5)."),
    (r"invalid host header|disallowedhost|bad request.*host|csrf",
     "The app is rejecting the Host header or origin. Check its base URL, "
     "allowed hosts or trusted proxy setting, and host_header in app.toml."),
    (r"provide a valid cache path|no such file or directory.*(framework/views|framework/cache)",
     "A bind mount is masking a directory the image ships populated; Podman "
     "bind mounts do not copy image content the way named volumes do. Seed the "
     "host folder from the image, then restart: podman run --rm --entrypoint sh "
     "<image> -c 'cd <workdir> && tar cf - <dir>' | tar xf - -C ~/srv/{name}/"),
    (r"disallowed function|error: 3763",
     "MySQL is refusing a generated column the app's migration needs (md5() and "
     "similar are not permitted there). MariaDB allows it. Change the database "
     "image, then wipe the data directory before restarting, because the old "
     "server's system tables are not readable by the new one."),
    (r"unknown database|access denied for user|connection refused.*3306",
     "The app cannot reach or log in to its database. Check the db container is "
     "active, that the host name matches its ContainerName on the shared "
     "network, and that the password is identical under every name the images "
     "expect (DB_PASSWORD and MYSQL_PASSWORD, for instance)."),
]


def cmd_doctor(a):
    name = a.name
    hints, state_hints = [], []
    if a.log:
        text = Path(a.log).read_text()
    else:
        need_systemd()
        text = journal(name, 200)
        rc, _ = sh("systemctl", "--user", "cat", f"{name}.service")
        if rc != 0:
            state_hints.append(
                f"Quadlet has not generated {name}.service. Check the file is "
                f"{name}.container in ~/.config/containers/systemd/ and that "
                f"daemon-reload ran. Validate with: {PROG} check {name}")
        else:
            st = unit_state(name)
            port = backend_port(name)
            # A backend_port that is also a direct port is not published on
            # loopback at all -- with direct_bind it is on the node's tailnet
            # address -- so connecting to 127.0.0.1 proves nothing about it.
            # Ask whether anything is listening instead, and leave the hint to
            # the direct_ports loop below.
            if (st.get("ActiveState") == "active" and port
                    and port not in direct_ports(name)
                    and not port_answers(port)):
                state_hints.append(
                    f"The unit is running but nothing answers on 127.0.0.1:{port}. "
                    f"Likely the app listens on a different port inside the "
                    f"container (compare PublishPort and backend_port), or it "
                    f"listens on 127.0.0.1 inside the container instead of 0.0.0.0.")
            for dport in direct_ports(name):
                if st.get("ActiveState") == "active" and not listening(dport):
                    state_hints.append(
                        f"The unit is running but nothing is listening on port "
                        f"{dport}, which direct_ports says this app serves "
                        f"itself. Check the app's own bind address: a process "
                        f"bound to 127.0.0.1 inside the container cannot be "
                        f"reached however the port is published. Confirm ufw is "
                        f"active too, since the tailscale0 rule is what keeps "
                        f"this port off your other interfaces.")
    lines = text.splitlines()
    for pat, hint in RULES:
        rx = re.compile(pat, re.I)
        hit = next((ln for ln in lines if rx.search(ln)), None)
        if hit:
            hints.append((hit, hint.format(name=name)))

    for h in state_hints:
        print(f"likely: {h}\n")
    for line, hint in hints:
        print(f"log:    {line.strip()[:160]}\nlikely: {hint}\n")
    if not hints and not state_hints:
        print("No known problem matched. Last log lines:")
        print("\n".join(lines[-15:]))


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(prog=PROG, description="Package and debug caddy-ts apps.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("pack", help="draft apps/NAME/ from a run command or compose file")
    s.add_argument("name")
    src = s.add_mutually_exclusive_group(required=True)
    src.add_argument("--run", help='a "podman run ..." or "docker run ..." command')
    src.add_argument("--compose", help="a compose file")
    s.add_argument("--https-port", type=int, help="give the app its own HTTPS port")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_pack)

    for cmd, fn, helptext in (("check", cmd_check, "lint the unit and app.toml"),
                              ("deploy", cmd_deploy, "check, then run deploy.sh"),
                              ("status", cmd_status, "unit state, port and recent logs"),
                              ("logs", cmd_logs, "the unit's journal"),
                              ("doctor", cmd_doctor, "plain-language hints for failures")):
        s = sub.add_parser(cmd, help=helptext)
        s.add_argument("name")
        s.set_defaults(fn=fn)
        if cmd == "deploy":
            s.add_argument("--force", action="store_true")
        if cmd == "logs":
            s.add_argument("-f", "--follow", action="store_true")
            s.add_argument("-n", type=int, default=50)
        if cmd == "doctor":
            s.add_argument("--log", help="read a saved log file instead of the journal")

    a = p.parse_args()
    if not (APPS / a.name).is_dir() and a.cmd != "pack" and a.cmd != "doctor":
        die(f"no apps/{a.name}/ directory")
    a.fn(a)


if __name__ == "__main__":
    main()
