"""Copy agent templates from installed ``.abt_packages/*/templates/``."""

from __future__ import annotations

import shutil
from pathlib import Path

from abt.packages.discovery import list_package_templates, safe_template_stem


def copy_package_agent_template(
    project_root: Path,
    ref: str,
    *,
    force: bool = False,
) -> list[Path]:
    """Copy ``templates/<name>/`` from a package into the project (agent + few_shots).

    *ref* is ``package_python_id.template_name`` (e.g. ``incident_toolkit.supervisor``).
    """
    ref = ref.strip()
    if "." not in ref:
        raise ValueError("Expected pkg_id.template_name, e.g. incident_toolkit.supervisor")
    pid, tname = ref.split(".", 1)
    pid = pid.strip()
    tname = safe_template_stem(tname.strip())
    root = project_root.resolve()
    for p_pyid, stem, agent_md in list_package_templates(root):
        if p_pyid == pid and stem == tname:
            tpl_dir = agent_md.parent
            written: list[Path] = []
            agents_dir = root / "agents"
            agents_dir.mkdir(parents=True, exist_ok=True)
            dest_agent = agents_dir / f"{tname}.md"
            if dest_agent.exists() and not force:
                raise FileExistsError(f"{dest_agent} exists; use --force to overwrite")
            shutil.copy2(agent_md, dest_agent)
            written.append(dest_agent)
            fs = tpl_dir / "few_shots"
            if fs.is_dir():
                few_root = root / "few_shots"
                few_root.mkdir(parents=True, exist_ok=True)
                for yf in sorted(fs.glob("*.yaml")):
                    dest = few_root / yf.name
                    if dest.exists() and not force:
                        raise FileExistsError(f"{dest} exists; use --force to overwrite")
                    shutil.copy2(yf, dest)
                    written.append(dest)
            return written
    raise FileNotFoundError(f"No template {ref!r} under .abt_packages/*/templates/ — run abt deps first.")


__all__ = ["copy_package_agent_template"]
