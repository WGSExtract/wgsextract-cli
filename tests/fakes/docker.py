"""Test stand-ins for docker."""

import json
from pathlib import Path
from typing import Any

from tests.fake_tool_launchers import python_tool

_FAKE_DOCKER = r"""
import csv, json, os, re, shlex, signal, subprocess, sys, time


def state():
    with open(os.path.join(ROOT, "state.json")) as source:
        return json.load(source)


def log(record):
    with open(os.path.join(ROOT, "docker.jsonl"), "a") as out:
        out.write(json.dumps(record) + "\n")


def flag(args, name):
    return args[args.index(name) + 1]


def safe_kill_pid(pid, sig):
    if type(pid) is not int or pid <= 1 or pid > 0x7FFFFFFF:
        raise ValueError(f"Refusing to signal invalid POSIX pid: {pid!r}")
    os.kill(pid, sig)


args, st = sys.argv[1:], state()
running = os.path.join(ROOT, "running")
if args[0] != "run":
    log({"cmd": args[0], "args": args})
if args[0] == "--version":
    print("Docker version 27.3.1, build ce12230")
elif args[0] == "info":
    if st["info_error"]:
        sys.exit(st["info_error"])
    print({"{{json .ServerVersion}}": '"27.3.1"', "{{.Architecture}}": st["arch"],
           "{{.MemTotal}}": str(st["mem_total"]),
           "{{json .Runtimes}}": st["runtimes"]}[flag(args, "--format")])
elif args[:2] == ["image", "inspect"]:
    image = st["images"].get(args[-1])
    if image is None:
        sys.exit(f"Error: No such image: {args[-1]}")
    if "--format" in args:
        print(image["id"] if flag(args, "--format") == "{{.Id}}" else image["platform"])
    else:
        system, _, machine = image["platform"].partition("/")
        print(json.dumps([{"Id": image["id"], "RepoDigests": image["digests"],
                           "Os": system, "Architecture": machine,
                           "Config": {"Labels": image.get("labels") or None}}]))
elif args[0] == "ps":
    if st["ps_error"]:
        sys.exit(st["ps_error"])
    label = flag(args, "--filter").removeprefix("label=")
    for name in sorted(os.listdir(running)):
        if json.load(open(os.path.join(running, name)))["label"] == label:
            print(name)
elif args[0] == "kill":
    # The daemon kills the container and, as it ran with --rm, removes it.
    record = os.path.join(running, args[1])
    try:
        pid = json.load(open(record))["pid"]
        os.unlink(record)
        safe_kill_pid(pid, signal.SIGKILL)
    except OSError:
        pass
elif args[0] == "events":
    name = next(f.split("=", 1)[1] for f in args if f.startswith("container="))
    while not os.path.exists(os.path.join(ROOT, "oom", name)):
        time.sleep(0.05)
    print("oom", flush=True)
    time.sleep(60)
elif args[0] == "run":
    opts, i = {"-e": [], "-v": [], "--mount": []}, 1
    while args[i].startswith("-"):
        if args[i] == "--rm" or args[i].startswith(("--pull=", "--network=")):
            opts[args[i].split("=")[0]], i = args[i], i + 1
        elif args[i] in ("-e", "-v", "--mount"):
            opts[args[i]].append(args[i + 1])
            i += 2
        else:
            opts[args[i]], i = args[i + 1], i + 2
    image, command = args[i], args[i + 1:]
    env = dict(e.split("=", 1) for e in opts["-e"])
    mounts = [v.split(":")[0] for v in opts["-v"]]
    for mount in opts["--mount"]:
        fields = dict(field.split("=", 1) for field in next(csv.reader([mount], strict=True)))
        if fields["type"] != "bind" or fields["source"] != fields["target"]:
            sys.exit("fake docker: expected a bind mount at the same host and container path")
        mounts.append(fields["target"])
    name = opts.get("--name", "anonymous")
    log({"cmd": "run", "image": image, "name": name, "label": opts.get("--label"),
         "entrypoint": opts.get("--entrypoint"), "pull": opts.get("--pull"),
         "network": opts.get("--network"),
         "gpus": opts.get("--gpus"), "cpus": opts.get("--cpus"), "env": env,
         "mounts": mounts,
         "command": command})
    if image not in st["images"]:
        sys.exit(f"docker: Error response from daemon: No such image: {image}")
    if "--gpus" in opts and not st["gpus"]:
        sys.exit("docker: Error response from daemon: could not select device driver with capabilities: [[gpu]]")
    # Images run as root unless given the caller's ids, leaving outputs in
    # mounted folders the caller can't change (Docker Desktop on Windows maps
    # ownership itself).
    if mounts and hasattr(os, "getuid") and opts.get("-u") != f"{os.getuid()}:{os.getgid()}":
        sys.exit("fake docker: would run as root and leave root-owned outputs")
    if opts.get("--entrypoint"):
        command = [opts["--entrypoint"], *command]
    # The container sees only the folders mounted into it: a link there to a
    # file outside them dangles.
    def visible(path):
        return any(os.path.commonpath([path, m]) == m for m in mounts) and (
            not os.path.exists(path) or any(
                os.path.commonpath([os.path.realpath(path), os.path.realpath(m)])
                == os.path.realpath(m) for m in mounts))
    words = shlex.split(command[2]) if command[:2] == ["/bin/bash", "-c"] else command
    paths = []
    for word in words:
        value = word.split("=", 1)[-1] if word.startswith("--") and "=" in word else word
        if value.startswith("/"):
            paths.append(value)
        else:
            paths.extend(re.findall(r"/[^\s\"']+", value))
    paths += [env.get("HOME"), env.get("TMPDIR"), opts.get("-w")]
    for path in paths:
        # The image's own folders, and its /tmp (HOME when none is given).
        if path and path != "/tmp" and not path.startswith(("/opt/", "/bin/", "/usr/")) and not visible(path):
            sys.exit(f"{path}: No such file or directory (not mounted in the container)")
    if command[0].startswith(("/opt/deepvariant/bin/", "/opt/bin/")):
        command[0] = os.path.join(DV_BIN, os.path.basename(command[0]))
    elif command[:2] == ["/bin/bash", "-c"]:
        command[2] = command[2].replace("/opt/deepvariant/bin/", DV_BIN + "/")
    container = {"PATH": f"{DV_BIN}:/usr/bin:/bin", **env, "FAKE_DV_IN_IMAGE": "1",
                 "FAKE_CONTAINER": name, "FAKE_OOM_DIR": os.path.join(ROOT, "oom"),
                 "FAKE_GPUS": "1" if "--gpus" in opts else "",
                 "FAKE_MOUNTS": os.pathsep.join(mounts)}
    record = os.path.join(running, name)
    process = subprocess.Popen(command, env=container, stdin=subprocess.DEVNULL, cwd=opts.get("-w"))
    with open(record, "w") as out:
        json.dump({"label": opts.get("--label"), "pid": process.pid}, out)
    try:
        code = process.wait()
    finally:
        try:
            os.unlink(record)
        except FileNotFoundError:
            pass
    sys.exit(code)
else:
    sys.exit(f"fake docker: unknown command {args}")
"""


class FakeDocker:
    """A `docker` in ``bindir`` whose images run the tools in ``dv_bin``
    (FakeDeepVariant's, or FakeClair3's) as /opt/deepvariant/bin or /opt/bin.

    A container sees only the folders mounted into it (paths outside them
    fail), its ``-e`` environment and no stdin, and must run as the caller
    (``-u``) on POSIX when it mounts folders; ``docker events`` reports an
    OOM kill a stage recorded. ``set`` changes the engine's answers: an
    ``info_error``, its ``arch``, ``mem_total`` and ``runtimes``, a
    ``ps_error``, or ``gpus`` (whether ``--gpus`` finds a GPU).
    ``runs`` are the commands it was given.
    """

    def __init__(self, bindir: Path, dv_bin: Path) -> None:
        self.root = bindir.parent / "docker-state"
        for folder in ("running", "oom"):
            (self.root / folder).mkdir(parents=True)
        self._state: dict[str, Any] = {
            "info_error": None, "arch": "x86_64", "mem_total": 0,
            "ps_error": None, "images": {}, "runtimes": '{"runc":{}}',
            "gpus": False,
        }  # fmt: skip
        self._save()
        header = f"ROOT = {str(self.root)!r}\nDV_BIN = {str(dv_bin)!r}\n"
        python_tool(bindir, "docker", header + _FAKE_DOCKER)

    def _save(self) -> None:
        (self.root / "state.json").write_text(json.dumps(self._state), encoding="utf-8")

    def set(self, **answers: object) -> None:
        self._state.update(answers)
        self._save()

    def add_image(
        self,
        image: str,
        *,
        image_id: str = "sha256:1",
        platform: str = "linux/amd64",
        repo_digests: tuple[str, ...] = (),
        labels: dict[str, str] | None = None,
    ) -> None:
        """``image`` as Docker has it: its local ``image_id``, the
        ``repo_digests`` it was pulled by (none for a local build) and its
        ``labels``."""
        self._state["images"][image] = {
            "id": image_id, "platform": platform, "digests": list(repo_digests),
            "labels": dict(labels or {}),
        }  # fmt: skip
        self._save()

    def keep_running(self, name: str, label: str | None) -> None:
        """List container ``name`` as running, as if its wgsextract was killed."""
        (self.root / "running" / name).write_text(
            json.dumps({"label": label, "pid": 0}), encoding="utf-8"
        )

    def stop(self, name: str) -> None:
        (self.root / "running" / name).unlink()

    def runs(self, cmd: str | None = "run") -> list[dict[str, Any]]:
        """Its ``cmd`` (run, kill, info, ...) commands, or all of them."""
        log = self.root / "docker.jsonl"
        records = (
            [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            if log.exists()
            else []
        )
        return [r for r in records if cmd in (None, r["cmd"])]

    def clear(self) -> None:
        """Forget the commands so far."""
        (self.root / "docker.jsonl").unlink(missing_ok=True)
