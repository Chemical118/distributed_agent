"""Initial coverage across all heads. No measurements, model calls or data downloads."""

from .policy import HEADS


def initial_tasks() -> list[dict]:
    jobs = []
    for name, heads in HEADS.items():
        for role, brief in (
            (
                "survey",
                "Map leading general and specialty reviews alongside original studies. Identify mechanisms, exceptions, competing explanations and discriminating observations before choosing methods. Return key papers for deeper reading.",
            ),
            (
                "inventory",
                "Check NCBI GEO, SRA or BioProject and complementary public data sources. Record accessions, files, assay, donors, condition, sample overlap and usable sample-size limits. Distinguish training from truly independent validation.",
            ),
        ):
            jobs.append(
                dict(id=f"{name}-{role}", role=role, heads=heads, question=f"{name}. {brief}")
            )
    for name, groups, brief in (
        (
            "cross-context",
            [],
            (
                "Which independent research questions emerge from the permitted public observations "
                "and from the limitations of existing methods? Consider several starting points before "
                "choosing a contribution or an AG2 comparison."
            ),
        ),
        (
            "cross-layer",
            ["chromatin", "splicing"],
            "Identify a cross-layer question requiring two AG2 heads, and how an independent control could expose measurement bias.",
        ),
    ):
        jobs.append(
            dict(
                id=name,
                role="hypothesis",
                heads=[h for g in groups for h in HEADS[g]],
                question=brief
                + " Do not assume the mechanism. Specify useful negative observations.",
            )
        )
    for name, brief in (
        (
            "prior-art",
            "Compare influential discoveries, models, methods, benchmarks and reusable resources including AlphaFold Kinome. Identify decisive external tests and limits on transfer to AG2.",
        ),
        (
            "cs-methods",
            "Study recent CS conference methods for generalizable model improvements on a named AG2 output. Specify a strong baseline, leakage controls and an external test on independent measurements.",
        ),
    ):
        jobs.append(
            dict(
                id=name,
                role="reading",
                heads=[h for group in HEADS.values() for h in group],
                question=brief,
            )
        )
    return jobs


def seed(queue):
    """Pin the available, common source files once, before independent assignments."""
    from .assets import import_cached
    from .policy import digest, encode, inside

    root = queue.root
    docs = root.parents[1] / "docs"
    packet = inside(root, "literature/primary.json")
    if not packet.exists():
        originals = []
        for filename, suffix in (
            ("AG2.pdf", "pdf3"),
            ("AG2_sup.xlsx", "xlsx"),
            ("AG_kinome.pdf", "pdf3"),
        ):
            path = docs / filename
            if path.is_symlink() or not path.is_file():
                continue
            sha = digest(path)
            key = f"{sha}-{suffix}"
            metadata = {"source": str(path), "sha256": sha, "key": key}
            try:
                copy = import_cached(root, key)
            except (ValueError, OSError) as error:
                # A missing or unverified entry never becomes evidence. The main
                # can use the original with the private cache explicitly selected.
                metadata["requires_private_index"] = type(error).__name__
            else:
                metadata["index"] = str(copy / "index.json")
                metadata["index_sha256"] = digest(copy / "index.json")
            originals.append(metadata)
        with packet.open("x") as file:
            file.write(encode(originals) + "\n")
    previous = queue.historic_seed_ids()
    tasks = [job for job in initial_tasks() if job["id"] not in previous]
    if not tasks:
        return {"added": [], "total_submitted": 0}
    for task in tasks:
        task["inputs"] = ["literature/primary.json"]
    return queue.add(tasks)
