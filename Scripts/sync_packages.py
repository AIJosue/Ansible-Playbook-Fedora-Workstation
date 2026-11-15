#!/usr/bin/env python3
"""Sync Scripts/packages.sh and Ansible YAML package lists with the live system.

Inspects installed DNF packages, confined/classic Snaps, system Flatpaks, and
user Flatpaks, reports additions and removals for each category, and updates:
  - Scripts/packages.sh
  - roles/snaps/defaults/main.yml
  - roles/flatpaks/defaults/main.yml
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

NON_APP_SNAP_TYPES = {"base", "core", "os", "snapd", "gadget", "kernel"}
RUNTIME_SNAP_PATTERNS = (
    "mesa-*",
    "gnome-3-*",
    "gnome-42-*",
    "gnome-46-*",
    "kf*-core*",
    "ffmpeg-*",
    "gtk-common-themes",
    "hunspell-dictionaries",
    "gaming-graphics-*",
    "lxqt-support-*",
)


def run_cmd(cmd: list[str]) -> str | None:
    """Run a command and return stdout on success, or None if missing/failed."""
    if not shutil.which(cmd[0]):
        return None
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    return res.stdout if res.returncode == 0 else None


def compute_diff(current: list[str], desired: list[str]) -> tuple[list[str], list[str]]:
    """Return sorted (additions, removals) between current and desired lists."""
    cur_set = set(current)
    des_set = set(desired)
    return sorted(des_set - cur_set), sorted(cur_set - des_set)


def read_yaml_list(lines: list[str], key: str) -> list[str]:
    """Read a top-level YAML list (inline [] or indented '- item' lines)."""
    items: list[str] = []
    in_section = False
    key_re = re.compile(rf"^{re.escape(key)}:\s*(.*)$")

    for line in lines:
        if not in_section:
            m = key_re.match(line)
            if m:
                rest = m.group(1).strip()
                if rest.startswith("[") and rest.endswith("]"):
                    inner = rest[1:-1].strip()
                    if inner:
                        items.extend(x.strip().strip("'\"") for x in inner.split(",") if x.strip())
                    return items
                in_section = True
            continue

        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line.startswith("  - "):
            val = line[4:].split("#", 1)[0].strip().strip("'\"")
            if val:
                items.append(val)
        elif not line.startswith(" "):
            break
    return items


def replace_yaml_list(lines: list[str], key: str, items: list[str]) -> list[str]:
    """Replace a top-level YAML list's items while preserving surrounding comments."""
    key_re = re.compile(rf"^{re.escape(key)}:\s*.*$")
    start_idx = None
    for idx, line in enumerate(lines):
        if key_re.match(line):
            start_idx = idx
            break

    if start_idx is None:
        raise ValueError(f"YAML key '{key}' not found.")

    end_idx = start_idx + 1
    while end_idx < len(lines):
        line = lines[end_idx]
        if line.strip() == "" or line.startswith("  - ") or line.startswith("  #"):
            end_idx += 1
        elif not line.startswith(" "):
            break
        else:
            end_idx += 1

    # Preserve trailing blank lines before the next top-level key
    trailing_blanks: list[str] = []
    while end_idx > start_idx + 1 and lines[end_idx - 1].strip() == "":
        end_idx -= 1
        trailing_blanks.append(lines[end_idx])
    trailing_blanks.reverse()

    if items:
        new_block = [f"{key}:\n"] + [f"  - {item}\n" for item in sorted(set(items))]
    else:
        new_block = [f"{key}: []\n"]

    return lines[:start_idx] + new_block + trailing_blanks + lines[end_idx:]


def _is_app_snap(name: str, notes: str) -> bool:
    """Return True if the installed snap is a user-facing application snap."""
    note_tokens = {n.strip() for n in notes.split(",") if n.strip() and n.strip() != "-"}
    if note_tokens & NON_APP_SNAP_TYPES:
        return False
    if _matches_any_pattern(name, list(RUNTIME_SNAP_PATTERNS)):
        return False

    snap_yaml = Path(f"/snap/{name}/current/meta/snap.yaml")
    if not snap_yaml.is_file():
        return True

    text = snap_yaml.read_text(encoding="utf-8", errors="replace")
    type_match = re.search(r"^type:\s*(\S+)", text, re.M)
    if type_match and type_match.group(1) in NON_APP_SNAP_TYPES:
        return False
    return bool(re.search(r"^apps:\s*$", text, re.M))


def query_snaps() -> tuple[list[str], list[str]] | None:
    """Return (confined_snaps, classic_snaps) installed on the system, or None."""
    out = run_cmd(["snap", "list"])
    if out is None:
        return None

    confined: list[str] = []
    classic: list[str] = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 6:
            continue
        name, notes = parts[0], parts[-1]
        if not _is_app_snap(name, notes):
            continue
        note_tokens = {n.strip() for n in notes.split(",")}
        if "classic" in note_tokens:
            classic.append(name)
        else:
            confined.append(name)
    return sorted(confined), sorted(classic)


def query_flatpaks(scope: str, apps_only: bool = True) -> dict[str, list[str]] | None:
    """Return {'flathub': [...], 'fedora': [...]} for 'system' or 'user' flatpaks."""
    cmd = ["flatpak", "list"]
    if apps_only:
        cmd.append("--app")
    cmd.extend([f"--{scope}", "--columns=application,origin"])
    out = run_cmd(cmd)
    if out is None:
        return None

    by_origin: dict[str, list[str]] = {"flathub": [], "fedora": []}
    for line in out.splitlines():
        parts = line.strip().split("\t")
        if len(parts) != 2:
            continue
        app_id, origin = parts[0].strip(), parts[1].strip()
        if origin in by_origin:
            by_origin[origin].append(app_id)
    return {k: sorted(v) for k, v in by_origin.items()}


def _parse_dnf_install_block(text: str) -> tuple[re.Match[str], list[str]]:
    """Extract the dnf install command block and its token list from packages.sh."""
    pattern = re.compile(
        r"(^\$SUDO dnf install[^\n]*\\\n)(.*?)(\s*\|\|\s*true\b)",
        re.M | re.S,
    )
    match = pattern.search(text)
    if not match:
        raise ValueError("Could not locate '$SUDO dnf install ... || true' block in Scripts/packages.sh")
    body = match.group(2).replace("\\\n", " ")
    tokens = shlex.split(body)
    return match, tokens


def _rpm_installed_set() -> tuple[set[str], set[str]] | None:
    """Return (installed_names, installed_provides) from rpm, or None."""
    names_out = run_cmd(["rpm", "-qa", "--qf", "%{NAME}\n"])
    if names_out is None:
        return None
    names = {line.strip() for line in names_out.splitlines() if line.strip()}
    prov_out = run_cmd(["rpm", "-qa", "--provides"])
    provides: set[str] = set()
    if prov_out:
        for line in prov_out.splitlines():
            cap = line.strip().split()[0] if line.strip() else ""
            if cap:
                provides.add(cap)
    return names, provides


def _nevra_to_name(nevra: str) -> str:
    """Strip epoch, version, release, and arch from an RPM NEVRA string."""
    # Example: cheat-0:4.4.2-15.fc45.x86_64 -> cheat
    no_arch = re.sub(r"\.[^.]+$", "", nevra)
    no_rel = re.sub(r"-[^-]+$", "", no_arch)
    no_ver = re.sub(r"-(?:\d+:)?[^-]+$", "", no_rel)
    return no_ver


def _query_user_dnf_installs() -> set[str]:
    """Find packages explicitly installed via 'dnf install' in dnf history."""
    hist = run_cmd(["dnf", "history", "list"])
    if not hist:
        return set()

    tx_ids: list[str] = []
    for line in hist.splitlines()[1:]:
        m = re.match(r"^\s*(\d+)\s+(.*?)\s+\d{4}-\d{2}-\d{2}\s+", line)
        if not m:
            continue
        tx_id, cmdline = m.group(1), m.group(2).strip()
        if re.match(r"^dnf5?\s+install\b", cmdline) and "://" not in cmdline:
            tx_ids.append(tx_id)

    installed_pkgs: set[str] = set()
    for tx_id in tx_ids:
        info = run_cmd(["dnf", "history", "info", tx_id])
        if not info:
            continue
        for line in info.splitlines():
            m = re.match(r"^\s*Install\s+(\S+)\s+User\s+", line)
            if m:
                installed_pkgs.add(_nevra_to_name(m.group(1)))
    return installed_pkgs


def _matches_any_pattern(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in patterns)


def query_dnf_diff(
    packages_sh_path: Path,
    exclude_patterns: list[str],
) -> tuple[list[str], list[str]] | None:
    """Compute (additions, removals) for Scripts/packages.sh."""
    rpm_info = _rpm_installed_set()
    if rpm_info is None:
        return None
    installed_names, installed_provides = rpm_info

    text = packages_sh_path.read_text(encoding="utf-8")
    _, tokens = _parse_dnf_install_block(text)

    explicit_pkgs = [t for t in tokens if not t.startswith("@") and "*" not in t and "?" not in t]
    glob_patterns = [t for t in tokens if "*" in t or "?" in t]

    removals = sorted(
        pkg for pkg in explicit_pkgs
        if pkg not in installed_names and pkg not in installed_provides
    )

    user_history_pkgs = _query_user_dnf_installs()
    explicit_set = set(explicit_pkgs)
    # Exclude packages that provide an already-listed virtual package (e.g. nodejs22 -> nodejs)
    provided_by_listed: set[str] = set()
    for pkg in explicit_pkgs:
        if pkg not in installed_names and pkg in installed_provides:
            prov_pkgs = run_cmd(["rpm", "-q", "--whatprovides", "--qf", "%{NAME}\n", pkg])
            if prov_pkgs:
                provided_by_listed.update(p.strip() for p in prov_pkgs.splitlines() if p.strip())

    additions = sorted(
        pkg for pkg in user_history_pkgs
        if pkg in installed_names
        and pkg not in explicit_set
        and pkg not in provided_by_listed
        and not _matches_any_pattern(pkg, glob_patterns)
        and not _matches_any_pattern(pkg, exclude_patterns)
    )
    return additions, removals


def update_dnf_packages_sh(path: Path, additions: list[str], removals: list[str]) -> None:
    """Apply additions and removals to the dnf install block in Scripts/packages.sh."""
    text = path.read_text(encoding="utf-8")
    match, _ = _parse_dnf_install_block(text)
    removal_set = set(removals)

    new_lines: list[str] = []
    for raw_line in match.group(2).splitlines():
        stripped = raw_line.strip()
        has_cont = stripped.endswith("\\")
        content = stripped[:-1].strip() if has_cont else stripped
        if not content:
            continue
        kept = [tok for tok in shlex.split(content) if tok not in removal_set]
        if not kept:
            continue
        formatted = " ".join(
            f"'{tok}'" if ("*" in tok or "?" in tok) else tok
            for tok in kept
        )
        new_lines.append(f"    {formatted} \\")

    if additions:
        new_lines.append(f"    {' '.join(sorted(additions))} \\")

    if not new_lines:
        raise ValueError("Refusing to write an empty dnf install block to Scripts/packages.sh")

    # Strip trailing backslash from the final package line before '|| true'
    new_lines[-1] = new_lines[-1].removesuffix(" \\")
    replacement = f"{match.group(1)}" + "\n".join(new_lines) + f"{match.group(3)}"
    updated = text[:match.start()] + replacement + text[match.end():]
    path.write_text(updated, encoding="utf-8")


def print_diff_report(sections: list[tuple[str, list[str], list[str]]]) -> bool:
    """Print additions and removals for each section; return True if any changes exist."""
    has_changes = False
    for label, additions, removals in sections:
        if additions or removals:
            has_changes = True
        print(f"\n[{label}]")
        if additions:
            print(f"  Additions (+{len(additions)}):")
            for item in additions:
                print(f"    + {item}")
        else:
            print("  Additions (+0): none")

        if removals:
            print(f"  Removals (-{len(removals)}):")
            for item in removals:
                print(f"    - {item}")
        else:
            print("  Removals (-0): none")
    return has_changes


def main() -> int:
    parser = argparse.ArgumentParser(description="Update packages.sh and Ansible YAMLs from installed packages.")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--dry-run", action="store_true", help="Report additions and removals without editing files.")
    parser.add_argument("-y", "--yes", action="store_true", help="Apply updates without confirmation prompt.")
    args = parser.parse_args()

    repo = args.repo_root
    packages_sh = repo / "Scripts" / "packages.sh"
    packages_yml = repo / "roles" / "packages" / "defaults" / "main.yml"
    snaps_yml = repo / "roles" / "snaps" / "defaults" / "main.yml"
    flatpaks_yml = repo / "roles" / "flatpaks" / "defaults" / "main.yml"

    exclude_dnf: list[str] = []
    if packages_yml.is_file():
        pkg_lines = packages_yml.read_text(encoding="utf-8").splitlines(keepends=True)
        exclude_dnf.extend(read_yaml_list(pkg_lines, "packages_cleanup_list"))
        exclude_dnf.extend(["Pinokio", "unigetui"])

    sections: list[tuple[str, list[str], list[str]]] = []

    dnf_diff = query_dnf_diff(packages_sh, exclude_dnf) if packages_sh.is_file() else None
    if dnf_diff is not None:
        sections.append(("packages.sh (dnf)", dnf_diff[0], dnf_diff[1]))
    else:
        print("Warning: rpm/dnf unavailable or Scripts/packages.sh missing; skipping DNF.", file=sys.stderr)

    snaps_lines = snaps_yml.read_text(encoding="utf-8").splitlines(keepends=True)
    cur_std_snaps = read_yaml_list(snaps_lines, "snap_packages_standard")
    cur_cls_snaps = read_yaml_list(snaps_lines, "snap_packages_classic")
    snap_state = query_snaps()
    if snap_state is not None:
        std_add, std_rem = compute_diff(cur_std_snaps, snap_state[0])
        cls_add, cls_rem = compute_diff(cur_cls_snaps, snap_state[1])
        sections.append(("confined snaps (roles/snaps/defaults/main.yml)", std_add, std_rem))
        sections.append(("classic snaps (roles/snaps/defaults/main.yml)", cls_add, cls_rem))
    else:
        print("Warning: 'snap' command unavailable; skipping snaps.", file=sys.stderr)

    fp_lines = flatpaks_yml.read_text(encoding="utf-8").splitlines(keepends=True)
    fp_updates: list[tuple[str, list[str]]] = []

    for scope, key_map in (
        ("system", (("flathub", "flatpak_flathub_packages"), ("fedora", "flatpak_fedora_packages"))),
        ("user", (("flathub", "flatpak_user_flathub_packages"), ("fedora", "flatpak_user_fedora_packages"))),
    ):
        apps_state = query_flatpaks(scope, apps_only=True)
        all_state = query_flatpaks(scope, apps_only=False)
        if apps_state is None or all_state is None:
            print(f"Warning: 'flatpak' command unavailable; skipping {scope}:flatpaks.", file=sys.stderr)
            continue
        for origin, key in key_map:
            cur = read_yaml_list(fp_lines, key)
            # Keep already-listed runtimes/extensions (e.g. VulkanLayer.*) if still installed
            desired = sorted(set(apps_state[origin]) | (set(cur) & set(all_state[origin])))
            add, rem = compute_diff(cur, desired)
            sections.append((f"{scope}:flatpaks [{origin}] (roles/flatpaks/defaults/main.yml)", add, rem))
            fp_updates.append((key, desired))

    has_changes = print_diff_report(sections)
    if not has_changes:
        print("\nNo additions or removals detected. All package files are up to date.")
        return 0

    if args.dry_run:
        print("\nDry-run mode: no files were modified.")
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            print("\nNon-interactive mode without --yes: no files were modified.", file=sys.stderr)
            return 1
        ans = input("\nApply these updates to packages.sh and YAML files? [y/N]: ").strip().lower()
        if ans not in {"y", "yes"}:
            print("Aborted. No files were modified.")
            return 0

    if dnf_diff is not None and (dnf_diff[0] or dnf_diff[1]):
        update_dnf_packages_sh(packages_sh, dnf_diff[0], dnf_diff[1])

    if snap_state is not None:
        snaps_lines = replace_yaml_list(snaps_lines, "snap_packages_standard", snap_state[0])
        snaps_lines = replace_yaml_list(snaps_lines, "snap_packages_classic", snap_state[1])
        snaps_yml.write_text("".join(snaps_lines), encoding="utf-8")

    if fp_updates:
        for key, items in fp_updates:
            fp_lines = replace_yaml_list(fp_lines, key, items)
        flatpaks_yml.write_text("".join(fp_lines), encoding="utf-8")

    print("\nUpdated packages.sh and YAML files successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
