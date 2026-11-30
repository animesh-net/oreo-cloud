"""What could be updated: OS packages and the images of the running containers.

Only looks; nothing is installed or pulled. The nightly report and `oreo update status` show
the result, and updating stays a manual `oreo update` command. OS packages come from the
package lists Ubuntu refreshes every day; images are compared with their registry by digest.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from oreo import net

HOST = Path("/proc/1/root")
# Registry logins, for private images such as this one.
DOCKER_CONFIGS = (HOST / "home/animesh/.docker/config.json", HOST / "root/.docker/config.json")
DOCKER_PACKAGES = ("docker", "containerd", "runc")
# The os-update and image-update aliases are set up as in the README; the long forms work
# without them.
# Pulled by hand; the photo app is pulled only by `update immich`, after its database dump.
OREO_SERVICES = "heartbeat agent"
OREO_IMAGE = "ghcr.io/animesh-net/oreo-cloud"
# oreo-ai is its own compose project in ~/oreo-ai, updated from its image after oreo-cloud.
OREO_AI_COMMAND = (
    "docker run --rm --pull always ghcr.io/animesh-net/oreo-ai | tar -xf - -C ~/oreo-ai"
    " && bash ~/oreo-ai/scripts/oreo-ai.sh on"
)
OS_COMMAND = "os-update, or: cd ~/oreo-cloud && docker compose run --rm agent update os"
ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
TIMEOUT = 30

Opener = Callable[..., object]
RemoteDigest = Callable[[str], str]


class UpdateCheckError(Exception):
    pass


def os_packages(run: net.Runner = net.host_run) -> tuple[list[str], list[str]]:
    """Names of the packages an upgrade would install, and those coming from a security pocket."""
    result = run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "--with-new-pkgs", "upgrade"])
    if result.returncode != 0:
        raise UpdateCheckError("apt-get could not simulate an upgrade")
    names, security = [], []
    for line in result.stdout.splitlines():
        match = re.match(r"Inst (\S+) (?:\[[^\]]*\] )?\((.*)\)", line)
        if match:
            names.append(match[1])
            if "-security" in match[2]:
                security.append(match[1])
    return names, security


def parse_reference(ref: str) -> tuple[str, str, str] | None:
    """Registry, repository and tag of an image reference; None when it is pinned to a digest,
    as Immich pins its database images on purpose."""
    if "@" in ref:
        return None
    name, tag = ref, "latest"
    if ":" in ref.rsplit("/", 1)[-1]:
        name, tag = ref.rsplit(":", 1)
    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return first, rest, tag
    return "docker.io", name if "/" in name else f"library/{name}", tag


def _credentials(registry: str) -> str | None:
    keys = [registry, f"https://{registry}"]
    if registry == "docker.io":
        keys += ["https://index.docker.io/v1/", "index.docker.io"]
    for path in DOCKER_CONFIGS:
        try:
            auths = json.loads(path.read_text()).get("auths", {})
        except (OSError, ValueError):
            continue
        for key in keys:
            if auths.get(key, {}).get("auth"):
                return auths[key]["auth"]
    return None


def _head(url: str, headers: dict, opener: Opener) -> str:
    request = urllib.request.Request(url, headers=headers, method="HEAD")
    with opener(request, timeout=TIMEOUT) as response:
        return response.headers["Docker-Content-Digest"]


def _retry_once(call: Callable[[], str]) -> str:
    """Registry lookups over the Pi's wifi sometimes time out once; a second try usually works."""
    try:
        return call()
    except urllib.error.HTTPError:
        raise
    except (TimeoutError, urllib.error.URLError):
        return call()


def remote_digest(ref: str, opener: Opener = urllib.request.urlopen) -> str:
    """The digest the registry serves for `ref` now, logging in with a token when it asks."""
    registry, repository, tag = parse_reference(ref)
    host = "registry-1.docker.io" if registry == "docker.io" else registry
    url = f"https://{host}/v2/{repository}/manifests/{tag}"
    headers = {"Accept": ACCEPT}
    try:
        return _retry_once(lambda: _head(url, headers, opener))
    except urllib.error.HTTPError as error:
        if error.code != 401:
            raise
        challenge = error.headers.get("WWW-Authenticate", "")
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    token_request = urllib.request.Request(
        params.pop("realm") + "?" + urllib.parse.urlencode(params)
    )
    login = _credentials(registry)
    if login:
        token_request.add_header("Authorization", f"Basic {login}")

    def fetch_token() -> str:
        with opener(token_request, timeout=TIMEOUT) as response:
            return response.read()

    body = json.loads(_retry_once(fetch_token))
    headers["Authorization"] = f"Bearer {body.get('token') or body['access_token']}"
    return _retry_once(lambda: _head(url, headers, opener))


def _local_digests(run: net.Runner, ref: str) -> set[str]:
    result = run(["docker", "image", "inspect", "-f", "{{json .RepoDigests}}", ref])
    if result.returncode != 0:
        return set()
    try:
        return {digest.split("@", 1)[1] for digest in json.loads(result.stdout) or []}
    except (ValueError, IndexError):
        return set()


def newer_images(
    run: net.Runner = net.host_run, remote: RemoteDigest = remote_digest
) -> tuple[list[str], list[str]]:
    """Images, by short name, with a newer version in their registry, and those that could
    not be checked. Images pinned to a digest are skipped."""
    result = run(["docker", "ps", "--format", "{{.Image}}"])
    if result.returncode != 0:
        raise UpdateCheckError("docker ps failed")
    running = [line.split("\t")[0] for line in result.stdout.splitlines() if line.strip()]
    refs = list(dict.fromkeys(running))
    newer, unchecked = [], []
    for ref in refs:
        if parse_reference(ref) is None:
            continue
        local = _local_digests(run, ref)
        if not local:
            continue
        name = parse_reference(ref)[1].rsplit("/", 1)[-1]
        try:
            if remote(ref) not in local:
                newer.append(name)
        except (OSError, KeyError, ValueError) as error:
            unchecked.append(f"{name} ({getattr(error, 'reason', error)})")
    return sorted(set(newer)), unchecked


def _images_command(newer: list[str]) -> str:
    """Immich and the proxy update through `update all`; this image needs a pull first, and
    its compose.yaml is written out so a changed one is applied in the same step. oreo-ai's
    images are updated last, from its own folder."""
    steps = ["cd ~/oreo-cloud"]
    if "oreo-cloud" in newer:
        steps.append(
            f"docker compose pull {OREO_SERVICES} && docker run --rm {OREO_IMAGE} show compose"
            " > compose.yaml && docker compose up -d"
        )
    steps.append("docker compose run --rm agent update all")
    if any(name.startswith("oreo-ai") for name in newer):
        steps.append(OREO_AI_COMMAND)
    command = "image-update, or: " + " && ".join(steps)
    if any(name.startswith("immich") for name in newer):
        command += " (read Immich's release notes first)"
    return command


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def summary(run: net.Runner = net.host_run, remote: RemoteDigest = remote_digest) -> list[str]:
    """One line for the OS and one for the images. Never raises: a check that cannot run says so."""
    lines = []
    try:
        names, security = os_packages(run)
        if names:
            parts = [_plural(len(names), "update") + " available"]
            if security:
                parts.append(f"{len(security)} security")
            docker = [name for name in names if name.startswith(DOCKER_PACKAGES)]
            if docker:
                parts.append("Docker: " + ", ".join(docker))
            lines.append(f"⬆️ OS: {', '.join(parts)}")
            lines.append(f"👉 Update the OS: {OS_COMMAND}")
        else:
            lines.append("✅ OS: up to date")
    except Exception as error:  # the report must go out whatever this check does
        lines.append(f"❔ OS: could not check for updates ({error})")
    try:
        newer, unchecked = newer_images(run, remote)
        if newer:
            lines.append(f"⬆️ Images: newer {', '.join(newer)}")
            lines.append(f"👉 Update the images: {_images_command(newer)}")
        else:
            lines.append("✅ Images: up to date")
        if unchecked:
            lines.append(f"❔ Images not checked: {', '.join(unchecked)}")
    except Exception as error:
        lines.append(f"❔ Images: could not check for updates ({error})")
    return lines


def reboot_needed() -> bool:
    try:
        return (HOST / "var/run/reboot-required").exists()
    except OSError:  # the host is out of reach, as outside the agent container
        return False


def report() -> list[str]:
    """The lines the nightly report adds: available updates, and a reboot if one is pending."""
    lines = summary()
    if reboot_needed():
        lines.append("🔁 Reboot needed after earlier updates (sudo reboot)")
    return lines
