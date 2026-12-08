"""Study S11 (DECISIONS.md section 12): how often is storage in public Terraform code labelled with an owner?

Reads the TerraDS source archive (doi:10.5281/zenodo.14217386) in place: nothing is unpacked to disk or executed.
Standard library only:  python3 -I scripts/terrads_labels.py TerraDS.tar.gz OUT.json [--sample N SEED]
"""

import hashlib
import io
import json
import posixpath
import random
import re
import sys
import tarfile
from collections import defaultdict

PRIMARY = {"aws_ebs_volume", "aws_efs_file_system", "aws_fsx_lustre_file_system", "aws_fsx_windows_file_system", "aws_fsx_ontap_file_system",
           "aws_fsx_openzfs_file_system", "azurerm_managed_disk", "azurerm_netapp_volume", "google_compute_disk",
           "google_compute_region_disk", "google_filestore_instance"}  # fmt: skip
SECONDARY = {"aws_s3_bucket", "aws_db_instance", "aws_rds_cluster", "aws_dynamodb_table", "aws_redshift_cluster", "azurerm_storage_account",
             "azurerm_mssql_database", "azurerm_postgresql_server", "azurerm_postgresql_flexible_server", "azurerm_mysql_server",
             "azurerm_mysql_flexible_server", "azurerm_cosmosdb_account", "google_storage_bucket", "google_bigquery_dataset"}  # fmt: skip
OWNER = {"owner", "owners", "team", "squad", "app", "application", "service", "project", "product", "department", "dept", "costcenter",
         "costcentre", "businessunit", "bu", "contact"}  # fmt: skip
CRITICAL = {"criticality", "critical", "tier", "sla", "priority", "importance", "classification"}
ENVIRONMENT = {"env", "environment", "stage"}

START = re.compile(r'"|#|//|/\*|<<[-~]?"?([A-Za-z_]\w*)"?[^\n]*\n')
BLOCK = re.compile(r"^[ \t]*(resource|locals|variable|provider)\b([^{}\n]*)\{", re.M)
ATTR = re.compile(r"^[ \t]*([\w-]+)[ \t]*(=(?!=)|(?=\{))", re.M)
KEY = re.compile(r'(?:^|[{,\n(])\s*"?([A-Za-z][\w .:/-]*?)"?\s*(?:=(?![=>])|:(?!:))')
REF = re.compile(r"\b(var|local)\.([\w-]+)")
OUTSIDE = re.compile(r"\b(?:var|local|module|data|each)\.|UNRESOLVED")


def interpolation_end(s: str, i: int) -> int:
    """Position after the brace that closes an interpolation whose content starts at ``i``."""
    depth = 1
    while i < len(s) and depth:
        if s[i] == '"':
            i = string_end(s, i)
            continue
        depth += (s[i] == "{") - (s[i] == "}")
        i += 1
    return i


def string_end(s: str, i: int) -> int:
    """Position after the string that starts at ``i``; its interpolations may contain strings of their own."""
    i += 1
    while i < len(s) and s[i] != "\n":
        if s[i] == '"':
            return i + 1
        if s[i] == "\\":
            i += 2
        elif s.startswith(("$${", "%%{"), i):
            i += 3
        elif s.startswith(("${", "%{"), i):
            i = interpolation_end(s, i + 2)
        else:
            i += 1
    return min(i, len(s))


def clean(text: str) -> tuple[str, str]:
    """(text without comments, same text with strings masked as well); both keep every position."""
    plain, masked, pos = [], [], 0
    while m := START.search(text, pos):
        i, s = m.start(), m.group(0)
        if s == '"':
            end = string_end(text, i)
        elif s in ("#", "//"):
            end = text.find("\n", i)
        elif s == "/*":
            end = text.find("*/", i) + 2 if "*/" in text[i:] else -1
        else:
            stop = re.compile(rf"^[ \t]*{m.group(1)}[ \t]*$", re.M).search(text, m.end())
            end = stop.end() if stop else -1
        end = end if end >= 0 else len(text)
        comment = s in ("#", "//", "/*")
        blank = re.sub(r"[^\n]", " ", text[i:end])
        plain += [text[pos:i], blank if comment else text[i:end]]
        masked += [text[pos:i], blank if comment else "_" * (end - i)]
        pos = end
    return "".join([*plain, text[pos:]]), "".join([*masked, text[pos:]])


def end_of(masked: str, i: int) -> int:
    """Position after the bracket that closes the one at ``i``."""
    depth = 0
    for j in range(i, len(masked)):
        depth += (masked[j] in "{[(") - (masked[j] in "}])")
        if depth == 0:
            return j + 1
    return len(masked)


def attributes(plain: str, masked: str) -> dict[str, str]:
    """Top-level attributes (and blocks) of a block body, as source text."""
    out, pos = {}, 0
    while m := ATTR.search(masked, pos):
        j = m.end()
        while j < len(masked) and masked[j] != "\n":
            j = end_of(masked, j) if masked[j] in "{[(" else j + 1
        out.setdefault(m.group(1), plain[m.end():j].strip())
        pos = max(j, m.end())
    return out


def resolve(expr: str, env: dict[tuple[str, str], str], depth: int = 4) -> str:
    """Replace var.x and local.x that stand for a whole map by their definition in the same directory."""
    if depth == 0:
        return expr
    return REF.sub(lambda m: resolve(env[m.group(1), m.group(2)], env, depth - 1) if (m.group(1), m.group(2)) in env else m.group(0), expr)


def unwrap(expr: str) -> str:
    """A string that is one interpolation, "${x}", is x; at any depth."""
    out, pos = [], 0
    while (i := expr.find('"', pos)) >= 0:
        end = string_end(expr, i)
        s = expr[i:end]
        whole = s.startswith('"${') and interpolation_end(s, 3) == len(s) - 1
        out += [expr[pos:i], unwrap(s[3:-2]) if whole else s]
        pos = end
    return "".join([*out, expr[pos:]])


def modern(expr: str) -> str:
    """Terraform 0.11 syntax, "${merge(var.tags, map("Key", value))}", rewritten as merge(var.tags, {"Key" = value})."""
    expr = unwrap(expr)
    while m := re.search(r"(?<![\w])map\(", expr):
        masked = clean(expr)[1]
        end = end_of(masked, m.end() - 1)
        args, depth, start = [], 0, m.end()
        for j in range(m.end(), end):
            depth += (masked[j] in "{[(") - (masked[j] in "}])")
            if (masked[j] == "," and depth == 0) or j == end - 1:
                args.append(expr[start:j].strip())
                start = j + 1
        pairs = "\n".join(f"{k} = {v}" for k, v in zip(args[::2], args[1::2], strict=False))
        expr = f"{expr[:m.start()]}{{\n{pairs}\n}}{expr[end:]}"
    return expr


def classify(expr: str) -> tuple[set[str], bool]:
    """(words found in the keys, whether further keys may come from outside)."""
    expr = modern(expr)
    outer, masked = [], clean(expr)[1]
    i = 0
    while i < len(masked):
        if masked[i] == "{":
            i = end_of(masked, i)
        else:
            outer.append(masked[i])
            i += 1
    words: set[str] = set()
    for key in KEY.findall(expr):
        parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", key)
        low = [p.lower() for p in parts]
        words |= set(low) | {a + b for a, b in zip(low, low[1:], strict=False)}
    return words, bool(OUTSIDE.search("".join(outer))) or bool(re.search(r"\{\s*for\b", masked))


def repository(files: dict[str, str]) -> list[dict]:
    if not any(t in x for x in files.values() for t in PRIMARY | SECONDARY):
        return []
    dirs: dict[str, dict] = defaultdict(lambda: {"env": {}, "res": []})
    defaults = []  # provider-wide tags, with the directory they were written in
    for name, text in files.items():
        plain, masked = clean(text)
        d, pos = dirs[posixpath.dirname(name)], 0
        while m := BLOCK.search(masked, pos):
            end = end_of(masked, m.end() - 1)
            kind, head = m.group(1), re.findall(r'"([^"]*)"', plain[m.start(2):m.end(2)]) or plain[m.start(2):m.end(2)].split()
            at = attributes(plain[m.end():end - 1], masked[m.end():end - 1])
            if kind == "locals":
                d["env"].update({("local", k): v for k, v in at.items()})
            elif kind == "variable" and head:
                v = at.get("default", "")
                if re.search(r"\w", v) and v.startswith("{"):
                    d["env"]["var", head[0]] = v
            elif kind == "provider":
                inner = at.get("default_tags", "").lstrip("= \n")[1:-1]
                defaults += [(d, (head or [""])[0].split("-")[0], x) for x in (attributes(*clean(inner)).get("tags", ""), at.get("default_labels", "")) if x]
            elif kind == "resource" and head and head[0] in PRIMARY | SECONDARY:
                d["res"].append((name, head, at.get("tags", at.get("labels", "")), plain[m.start():end]))
            pos = end
    out = []
    wide = [(cloud, *classify(resolve(x, d["env"]))) for d, cloud, x in defaults]
    for d in dirs.values():
        for name, head, tags, src in d["res"]:
            expr = resolve(tags, d["env"])
            words, open_ = classify(expr)
            dw = {w for cloud, ws, _ in wide if head[0].startswith(cloud + "_") for w in ws}
            words, open_ = words | dw, open_ or any(o for cloud, _, o in wide if head[0].startswith(cloud + "_"))
            out.append({"file": name, "type": head[0], "name": head[-1], "primary": head[0] in PRIMARY, "tagged": bool(words) or open_, "open": open_,
                        "owner": bool(words & OWNER), "critical": bool(words & CRITICAL), "environment": bool(words & ENVIRONMENT), "src": src, "expr": expr, "default": sorted(dw)})  # fmt: skip
    return out


def repositories(path: str):
    with tarfile.open(path, "r|gz") as outer:
        for m in outer:
            if not m.isfile() or not m.name.endswith(".tar.gz"):
                continue
            files = {}
            try:
                with tarfile.open(fileobj=io.BytesIO(outer.extractfile(m).read()), mode="r:gz") as inner:
                    for f in inner:
                        if f.isfile() and f.name.endswith(".tf") and f.size < 2_000_000:
                            files[f.name] = inner.extractfile(f).read().decode("utf-8", "replace")
            except (tarfile.TarError, OSError, EOFError):
                continue
            yield posixpath.basename(m.name)[:-7], files


def missing(repos: list[list[dict]], key: str, upper: bool) -> dict:
    """Share of resources without the label: mean over repositories with a 95% bootstrap interval, and pooled."""
    has = lambda r: r[key] or (upper and r["open"])  # noqa: E731
    shares = [1 - sum(map(has, rs)) / len(rs) for rs in repos]
    rng = random.Random(0)
    boot = sorted(sum(rng.choices(shares, k=len(shares))) / len(shares) for _ in range(1000))
    every = [r for rs in repos for r in rs]
    return {"mean": sum(shares) / len(shares), "ci": [boot[25], boot[974]], "pooled": 1 - sum(map(has, every)) / len(every)}


def summary(repos: list[list[dict]]) -> dict:
    out = {"repositories": len(repos), "resources": sum(map(len, repos)),
           "untagged": missing(repos, "tagged", False), "unresolved": sum(r["open"] and not r["owner"] for rs in repos for r in rs)}  # fmt: skip
    for key in ("owner", "critical", "environment"):
        out[key] = {"unresolved counts as missing": missing(repos, key, False), "unresolved counts as present": missing(repos, key, True)}
    return out


def main() -> None:
    path, target = sys.argv[1], sys.argv[2]
    seen, groups, total = set(), {"primary": [], "all storage": []}, 0
    for _, files in repositories(path):
        total += 1
        rs = repository(files)
        for group in groups:
            part = [r for r in rs if r["primary"] or group != "primary"]
            h = (group, hashlib.sha256("\n".join(sorted(r["src"] for r in part)).encode()).hexdigest())
            if part and h not in seen:
                seen.add(h)
                groups[group].append(part)
    out = {"repositories read": total, **{g: summary(x) for g, x in groups.items()},
           "primary, 10 or more resources": summary([r for r in groups["primary"] if len(r) >= 10])}  # fmt: skip
    with open(target, "w") as f:
        json.dump(out, f, indent=1)
    if "--sample" in sys.argv:
        n = int(sys.argv[sys.argv.index("--sample") + 1])
        for r in random.Random(int(sys.argv[-1])).sample([r for rs in groups["primary"] for r in rs], n):
            print(json.dumps(r))
    else:
        print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
