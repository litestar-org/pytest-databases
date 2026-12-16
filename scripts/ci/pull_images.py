"""Pull and mirror manifest-owned provider images with mirror fallback and jittered retries.

Docker and Skopeo are invoked exclusively with resolved executables and fixed argument vectors.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.ci.select_provider_tests import load_manifest, validate_manifest

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import Any

__all__ = (
    "DEFAULT_GHCR_MIRROR_REPO",
    "OFFICIAL_REGISTRY_ALIASES",
    "UnknownProviderError",
    "encode_mirror_tag",
    "main",
    "mirror_image_reference",
    "pull_provider_images",
    "resolve_pull_candidates",
    "split_image_reference",
    "sync_mirror_images",
)

DEFAULT_GHCR_MIRROR_REPO = "ghcr.io/litestar-org/pytest-databases/ci-mirror"

OFFICIAL_REGISTRY_ALIASES: dict[str, str] = {
    "axllent/mailpit": "ghcr.io/axllent/mailpit",
    "chrislusf/seaweedfs": "ghcr.io/chrislusf/seaweedfs",
    "gizmodata/gizmosql": "ghcr.io/gizmodata/gizmosql",
    "gvenzl/oracle-free": "ghcr.io/gvenzl/oracle-free",
    "library/elasticsearch": "docker.elastic.co/elasticsearch/elasticsearch",
    "rustfs/rustfs": "ghcr.io/rustfs/rustfs",
    "valkey/valkey": "ghcr.io/valkey-io/valkey",
}

_DOCKER_HUB_HOSTS: frozenset[str] = frozenset({
    "docker.io",
    "index.docker.io",
    "registry-1.docker.io",
})
_INVALID_TAG_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")
_MAX_OCI_TAG_LENGTH = 128
_SYSTEM_RANDOM = random.SystemRandom()


class UnknownProviderError(ValueError):
    """Raised when a provider ID is absent from the validated manifest."""


def split_image_reference(image: str) -> tuple[str | None, str, str]:
    """Split an OCI image reference into registry host, repository path, and reference suffix.

    Docker Hub images return ``None`` for the registry host and normalize official library
    references to ``library/<name>``. Missing tags default to ``:latest``.

    Args:
        image: Canonical OCI image reference string.

    Returns:
        Tuple of ``(registry_host, repo_path, reference_suffix)``.
    """
    if "@" in image:
        name_part, digest_part = image.split("@", 1)
        reference_suffix = f"@{digest_part}"
        if ":" in name_part.rsplit("/", 1)[-1]:
            name_part = name_part.rsplit(":", 1)[0]
    else:
        last_segment = image.rsplit("/", 1)[-1]
        if ":" in last_segment:
            name_part, tag_part = image.rsplit(":", 1)
            reference_suffix = f":{tag_part}"
        else:
            name_part = image
            reference_suffix = ":latest"

    parts = name_part.split("/", 1)
    if len(parts) == 2 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        host, repo = parts[0], parts[1]
        if host.lower() in _DOCKER_HUB_HOSTS:
            normalized_repo = repo if "/" in repo else f"library/{repo}"
            return None, normalized_repo, reference_suffix
        return host, repo, reference_suffix

    normalized_repo = name_part if "/" in name_part else f"library/{name_part}"
    return None, normalized_repo, reference_suffix


def encode_mirror_tag(image: str) -> str:
    """Encode a Docker Hub image reference into a deterministic OCI tag for a single mirror repo.

    Args:
        image: Canonical Docker Hub image reference.

    Returns:
        Valid lowercase OCI tag name capped at 128 characters.
    """
    _, repo_path, reference_suffix = split_image_reference(image)
    raw_ref = reference_suffix.lstrip(":@").replace(":", "-")
    encoded = f"{repo_path.replace('/', '--')}--{raw_ref}".lower()
    sanitized = _INVALID_TAG_CHARS.sub("-", encoded).strip(".-")
    if len(sanitized) <= _MAX_OCI_TAG_LENGTH:
        return sanitized
    digest = hashlib.sha256(encoded.encode()).hexdigest()[:12]
    prefix_limit = _MAX_OCI_TAG_LENGTH - len(digest) - 1
    return f"{sanitized[:prefix_limit].rstrip('.-')}-{digest}"


def mirror_image_reference(image: str, mirror_repo: str) -> str | None:
    """Build the mirror image reference for a Docker Hub image.

    Args:
        image: Canonical OCI image reference.
        mirror_repo: Target mirror repository path (for example ``ghcr.io/org/repo/ci-mirror``).

    Returns:
        Mirrored image reference, or ``None`` when ``image`` is not hosted on Docker Hub.
    """
    registry, _, _ = split_image_reference(image)
    if registry is not None:
        return None
    normalized_repo = mirror_repo.strip().rstrip("/").lower()
    if not normalized_repo:
        return None
    return f"{normalized_repo}:{encode_mirror_tag(image)}"


def resolve_pull_candidates(
    image: str,
    *,
    mirror_repo: str | None = None,
    include_mirror_repo: bool = True,
) -> list[str]:
    """Return ordered pull candidates for an image, trying non-Docker-Hub mirrors first.

    Non-Docker-Hub images are returned unchanged. Docker Hub images check the configured
    GHCR mirror repository, verified upstream non-Docker-Hub registries, ``mirror.gcr.io``,
    ``public.ecr.aws/docker/library`` (for official images), and finally the canonical
    Docker Hub reference.

    Args:
        image: Canonical OCI image reference.
        mirror_repo: Optional GHCR mirror repository path.
        include_mirror_repo: Whether to include ``mirror_repo`` as the first candidate.

    Returns:
        Ordered, deduplicated list of image references to try.
    """
    registry, repo_path, reference_suffix = split_image_reference(image)
    if registry is not None:
        return [image]

    candidates: list[str] = []
    if include_mirror_repo and mirror_repo:
        mirrored = mirror_image_reference(image, mirror_repo)
        if mirrored is not None:
            candidates.append(mirrored)

    alias = OFFICIAL_REGISTRY_ALIASES.get(repo_path)
    if alias is not None:
        candidates.append(f"{alias}{reference_suffix}")

    candidates.append(f"mirror.gcr.io/{repo_path}{reference_suffix}")
    if repo_path.startswith("library/"):
        candidates.append(f"public.ecr.aws/docker/{repo_path}{reference_suffix}")
    candidates.append(image)

    seen: set[str] = set()
    ordered: list[str] = []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered


def pull_provider_images(
    manifest: Mapping[str, Any],
    provider_id: str,
    *,
    run_command: Callable[[list[str]], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[float], float] | None = None,
    attempts: int = 5,
    workers: int = 2,
    docker_executable: str = "docker",
    mirror_repo: str | None = None,
    skip_existing: bool = True,
) -> list[str]:
    """Pull a provider's images via mirror fallback and return any terminal failures.

    Mirrored pulls are tagged back to the canonical manifest image name so tests always
    resolve the expected image locally without contacting Docker Hub.

    Args:
        manifest: Validated CI provider manifest mapping.
        provider_id: Provider identifier from ``manifest["providers"]``.
        run_command: Optional command execution hook returning ``True`` on exit code 0.
        sleep: Sleep callable used between retry attempts.
        jitter: Optional jitter callable receiving max jitter seconds and returning an offset.
        attempts: Maximum retry rounds across the candidate list.
        workers: Maximum concurrent image pull threads.
        docker_executable: Path or name of the Docker binary.
        mirror_repo: Optional GHCR mirror repository path checked before public mirrors.
        skip_existing: Skip pulling when ``docker image inspect`` succeeds locally.

    Returns:
        Sorted list of canonical image references that could not be pulled.

    Raises:
        UnknownProviderError: If ``provider_id`` is absent from ``manifest``.
        ValueError: If ``attempts`` is less than 1.
    """
    runner = _default_run_command if run_command is None else run_command
    jitter_fn = _default_jitter if jitter is None else jitter
    providers = manifest["providers"]
    if provider_id not in providers:
        message = f"unknown provider: {provider_id}"
        raise UnknownProviderError(message)
    if attempts < 1:
        message = "attempts must be at least one"
        raise ValueError(message)

    def pull(image: str) -> str | None:
        if skip_existing and runner([docker_executable, "image", "inspect", image]):
            return None
        candidates = resolve_pull_candidates(image, mirror_repo=mirror_repo)
        for attempt in range(1, attempts + 1):
            for candidate in candidates:
                if not runner([docker_executable, "pull", candidate]):
                    continue
                if candidate == image:
                    sys.stdout.write(f"pulled {image}\n")
                    return None
                if runner([docker_executable, "tag", candidate, image]):
                    runner([docker_executable, "rmi", candidate])
                    sys.stdout.write(f"pulled {image} via {candidate}\n")
                    return None
            if attempt < attempts:
                sleep(_retry_delay(attempt, jitter_fn))
        return image

    images = providers[provider_id]["images"]
    if not images:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(images))) as executor:
        return sorted(failure for failure in executor.map(pull, images) if failure is not None)


def sync_mirror_images(
    manifest: Mapping[str, Any],
    *,
    mirror_repo: str = DEFAULT_GHCR_MIRROR_REPO,
    provider_ids: Sequence[str] | None = None,
    run_command: Callable[[list[str]], bool] | None = None,
    inspect_digest: Callable[[str], str | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[float], float] | None = None,
    attempts: int = 3,
    skopeo_executable: str = "skopeo",
    authfile: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Mirror unique Docker Hub manifest images into a single GHCR repository using Skopeo.

    Args:
        manifest: Validated CI provider manifest mapping.
        mirror_repo: Destination GHCR repository path.
        provider_ids: Optional subset of provider IDs to mirror; defaults to all providers.
        run_command: Optional command execution hook returning ``True`` on exit code 0.
        inspect_digest: Optional callable returning an image manifest digest or ``None``.
        sleep: Sleep callable used between retry attempts.
        jitter: Optional jitter callable receiving max jitter seconds and returning an offset.
        attempts: Maximum retry rounds per image.
        skopeo_executable: Path or name of the Skopeo binary.
        authfile: Optional Docker/containers auth JSON file path forwarded to Skopeo.

    Returns:
        Tuple of ``(copied, skipped, failed)`` sorted canonical image lists.

    Raises:
        UnknownProviderError: If any requested provider ID is absent from ``manifest``.
        ValueError: If ``attempts`` is less than 1.
    """
    if attempts < 1:
        message = "attempts must be at least one"
        raise ValueError(message)

    providers = manifest["providers"]
    selected = sorted(providers) if provider_ids is None else list(provider_ids)
    for provider_id in selected:
        if provider_id not in providers:
            message = f"unknown provider: {provider_id}"
            raise UnknownProviderError(message)

    runner = _default_run_command if run_command is None else run_command
    jitter_fn = _default_jitter if jitter is None else jitter
    digest_fn = (
        (lambda ref: _skopeo_inspect_digest(skopeo_executable, ref, authfile=authfile))
        if inspect_digest is None
        else inspect_digest
    )

    docker_hub_images = sorted({
        image
        for provider_id in selected
        for image in providers[provider_id]["images"]
        if split_image_reference(image)[0] is None
    })

    copied: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []

    for image in docker_hub_images:
        destination = mirror_image_reference(image, mirror_repo)
        if destination is None:
            continue
        sources = resolve_pull_candidates(image, include_mirror_repo=False)
        dest_digest = digest_fn(destination)
        outcome = _sync_single_image(
            sources=sources,
            destination=destination,
            dest_digest=dest_digest,
            runner=runner,
            digest_fn=digest_fn,
            sleep=sleep,
            jitter_fn=jitter_fn,
            attempts=attempts,
            skopeo_executable=skopeo_executable,
            authfile=authfile,
        )
        if outcome == "copied":
            copied.append(image)
        elif outcome == "skipped":
            skipped.append(image)
        else:
            failed.append(image)

    return copied, skipped, failed


def main(argv: Sequence[str] | None = None) -> int:
    """Pull images for one provider or synchronize Docker Hub images to a GHCR mirror."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--mirror-repo", default=os.environ.get("CI_IMAGE_MIRROR_REPO", ""))
    parser.add_argument("--no-skip-existing", action="store_true")
    parser.add_argument("--sync-mirror", action="store_true")
    parser.add_argument("--authfile", default="")
    args = parser.parse_args(argv)

    manifest = load_manifest()
    validate_manifest(manifest)

    if args.sync_mirror:
        return _run_sync_mirror_cli(manifest, args)

    if not args.provider:
        sys.stderr.write("--provider is required unless --sync-mirror is set\n")
        return 2

    providers = manifest["providers"]
    if args.provider not in providers:
        sys.stderr.write(f"unknown provider: {args.provider}\n")
        return 2
    if not providers[args.provider]["images"]:
        return 0
    docker_executable = shutil.which("docker")
    if docker_executable is None:
        sys.stderr.write("docker executable was not found\n")
        return 2
    failures = pull_provider_images(
        manifest,
        args.provider,
        workers=args.workers,
        docker_executable=docker_executable,
        mirror_repo=args.mirror_repo or None,
        skip_existing=not args.no_skip_existing,
    )
    if failures:
        sys.stderr.write(f"failed to pull required images: {', '.join(failures)}\n")
        return 1
    return 0


def _run_sync_mirror_cli(manifest: Mapping[str, Any], args: argparse.Namespace) -> int:
    skopeo_executable = shutil.which("skopeo")
    if skopeo_executable is None:
        sys.stderr.write("skopeo executable was not found\n")
        return 2

    provider_ids: list[str] | None = None
    if args.provider:
        provider_ids = [item.strip() for item in args.provider.split(",") if item.strip()]

    authfile = args.authfile or _discover_docker_authfile()
    mirror_repo = args.mirror_repo or DEFAULT_GHCR_MIRROR_REPO
    try:
        copied, skipped, failed = sync_mirror_images(
            manifest,
            mirror_repo=mirror_repo,
            provider_ids=provider_ids,
            skopeo_executable=skopeo_executable,
            authfile=authfile,
        )
    except UnknownProviderError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    sys.stdout.write(
        f"mirror sync complete ({mirror_repo}): copied={len(copied)} skipped={len(skipped)} failed={len(failed)}\n"
    )
    if failed:
        sys.stderr.write(f"failed to mirror images: {', '.join(failed)}\n")
        return 1
    return 0


def _sync_single_image(
    *,
    sources: Sequence[str],
    destination: str,
    dest_digest: str | None,
    runner: Callable[[list[str]], bool],
    digest_fn: Callable[[str], str | None],
    sleep: Callable[[float], None],
    jitter_fn: Callable[[float], float],
    attempts: int,
    skopeo_executable: str,
    authfile: str | None,
) -> str:
    auth_args = ["--authfile", authfile] if authfile else []
    for attempt in range(1, attempts + 1):
        for source in sources:
            src_digest = digest_fn(source)
            if src_digest is None:
                continue
            if dest_digest is not None and src_digest == dest_digest:
                return "skipped"
            copy_all_cmd = [
                skopeo_executable,
                "copy",
                "--all",
                "--retry-times",
                "3",
                *auth_args,
                f"docker://{source}",
                f"docker://{destination}",
            ]
            if runner(copy_all_cmd):
                return "copied"
            copy_v2s2_cmd = [
                skopeo_executable,
                "copy",
                "--format",
                "v2s2",
                "--retry-times",
                "3",
                *auth_args,
                f"docker://{source}",
                f"docker://{destination}",
            ]
            if runner(copy_v2s2_cmd):
                return "copied"
        if attempt < attempts:
            sleep(_retry_delay(attempt, jitter_fn))
    return "failed"


def _retry_delay(attempt: int, jitter_fn: Callable[[float], float]) -> float:
    base = min(60.0, float(attempt * attempt * 5))
    return base + max(0.0, float(jitter_fn(base * 0.5)))


def _default_jitter(span: float) -> float:
    return _SYSTEM_RANDOM.uniform(0.0, span)


def _discover_docker_authfile() -> str | None:
    docker_config = Path.home() / ".docker" / "config.json"
    if docker_config.is_file():
        return str(docker_config)
    return None


def _skopeo_inspect_digest(skopeo_executable: str, image: str, *, authfile: str | None = None) -> str | None:
    cmd = [skopeo_executable, "inspect", "--raw"]
    if authfile:
        cmd.extend(["--authfile", authfile])
    cmd.append(f"docker://{image}")
    completed = subprocess.run(cmd, check=False, capture_output=True, timeout=60)
    if completed.returncode != 0 or not completed.stdout:
        return None
    return f"sha256:{hashlib.sha256(completed.stdout).hexdigest()}"


def _default_run_command(command: list[str]) -> bool:
    return subprocess.run(command, check=False, timeout=600).returncode == 0


if __name__ == "__main__":
    raise SystemExit(main())
