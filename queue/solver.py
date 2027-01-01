"""The pages of a solver benchmark run by the app (MadIPM, MadFuse: https://benchmark.madsuite.org/madipm/), rendered
on request from the result files in the uploads root (`<prefix>-x<id>-<target>/<machine>/<set>_<config>.csv`,
the rows of MadNLPBenchmark.jl's format). Standard library only.

The pages are MadNLP's (src/site.jl): a summary of a row per set and a column group per solver with the
instances solved and the shifted geometric mean of the solve time, a failure counting as the wall
limit, over the instances every column has a result for (Sungho); and a page per set with every
instance. A run's page shows its configurations side by side, the reference solver among them; a
report's, the configurations of its runs."""

import csv
import html
import json
import math
import os
import re
import time

WALL = 600.0          # the benchmark's limit on a solve, in seconds (Sungho, 2026-11-15)
SHIFT = 10.0
SOLVED = ("1", "2")
NAME = re.compile(r"[A-Za-z0-9_.+-]{1,100}")
e = html.escape


def read_rows(path):
    try:
        with open(path, newline="") as f:
            return {r["case"]: r for r in csv.DictReader(f) if r.get("case")}
    except OSError:
        return {}


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return math.nan


def roots_of(root):
    """The run folders of a column: one, or several whose sets are put together."""
    return root if isinstance(root, tuple) else (root,)


def results_of(root):
    """`results` of a column, the sets of its runs together."""
    out = {}
    for r in roots_of(root):
        for machine, files in results(r).items():
            out.setdefault(machine, {}).update(files)
    return out


def results(root):
    """`machine => {(set, config): {case: row}}` of a run's folder."""
    out = {}
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for m in names:
        d = os.path.join(root, m)
        if not NAME.fullmatch(m) or m.startswith(".") or not os.path.isdir(d):
            continue
        files = {}
        for f in sorted(os.listdir(d)):
            mm = re.fullmatch(rf"({SET_NAME})_([A-Za-z0-9_.+-]+)\.csv", f)
            if mm:
                files[(mm[1], mm[2])] = read_rows(os.path.join(d, f))
        if files:
            out[m] = files
    return out


def updated(roots):
    latest = 0.0
    for root in roots:
        for dirpath, _, files in os.walk(root):
            latest = max([latest] + [os.stat(os.path.join(dirpath, f)).st_mtime for f in files if f.endswith(".csv")])
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(latest or time.time()))


def meta(root, machine, config=None, former=()):
    """The metadata of a run's results on a machine: the first file's, or the first of a configuration, by its name or a former one."""
    out = {}
    try:
        ends = tuple(f"_{c}.csv.meta.toml" for c in (config, *former)) if config else ".csv.meta.toml"
        name = next(f for f in sorted(os.listdir(os.path.join(root, machine))) if f.endswith(ends) and (not config or re.fullmatch(SET_NAME, f[:-len(next(x for x in ends if f.endswith(x)))])))
        with open(os.path.join(root, machine, name)) as f:
            for line in f:
                m = re.fullmatch(r'\s*([A-Za-z0-9_]+)\s*=\s*"?(.*?)"?\s*', line.rstrip("\n"))
                if m:
                    out[m[1]] = m[2]
    except (OSError, StopIteration):
        pass
    return out


def machine_line(root, machine):
    m = meta(root, machine)
    runtime = f'ROCm {m["rocm_runtime"]}' if m.get("rocm_runtime") else f'CUDA {m.get("cuda_runtime", "")}'
    parts = [m.get("host", ""), m.get("cpu_model", ""), f'{m["gpu_name"]}, {runtime}' if m.get("gpu_name") else ""]
    if m.get("device") == "cpu" and re.fullmatch(r"[1-9][0-9]{0,3}", m.get("threads", "")):
        workers = m.get("workers", "")      # problems solved side by side share the memory, which their times show
        parts.append(f'{m["threads"]} thread{"" if m["threads"] == "1" else "s"} a solve' + (f', {"one problem" if workers == "1" else workers + " problems"} at a time' if workers else ""))
    # the commit of the instances' own repository, where a run's problems have one
    if re.fullmatch(r"[0-9a-f]{8,40}", m.get("instances_commit", "")):
        parts.append(f'instances {m["instances_commit"][:8]}')
    return ", ".join(p for p in parts if p)


LINEAR = re.compile(r"running with (?:linear solver )?([A-Za-z][A-Za-z0-9]*)(?: v?([0-9][0-9.]*))?")
FOUND = {}              # what `logged_linear_solver` has found: a log's first line does not change


def logged_linear_solver(root, machine, config):
    """The linear solver a solver names at the top of its log, with its version: of the first log of the configuration."""
    key = (root, machine, config)
    if key in FOUND:
        return FOUND[key]
    logs = os.path.join(root, machine, "logs")
    try:
        for s in sorted(os.listdir(logs)):
            with os.scandir(os.path.join(logs, s)) as files:
                path = next((f.path for f in files if f.name.endswith(f"__{config}.txt") and f.is_file(follow_symlinks=False)), None)
            if path:
                with open(path, errors="replace") as f:
                    m = LINEAR.search(f.read(4000))
                if m:
                    FOUND[key] = " ".join(x for x in (m[1].upper() if m[1].lower().startswith("ma") else m[1], (m[2] or "").rstrip(".")) if x)
                    return FOUND[key]
    except OSError:
        pass
    return ""


def describe(cols, i, machine):
    """What a curve is of (Sungho): `(modeling system, solver, linear solver, device)`, each from the run's records, or ""."""
    label, root, config = cols.cols[i]
    machines = list(cols.res[root]) if i in cols.refs else [cols.machine_of(i, machine)]
    for r in roots_of(root):
        for at in machines:
            m = meta(r, at, config, cols.former.get(config, ()))
            if not m:
                continue
            own = m.get("config", "").startswith("madfuse") or config.startswith("madfuse")
            instances = m.get("instances_commit", "")[:8]
            modeling = (f"MadFuse models {instances}" if own and instances else f'ExaModels, compiled (CNLPLib {m["pkg_CNLPLib"]})' if m.get("pkg_CNLPLib") else
                        f'ExaModels {m["pkg_ExaModels"]}' if m.get("pkg_ExaModels") else "")
            linear = next((x for c in (config, *cols.former.get(config, ())) for x in [logged_linear_solver(r, at, c)] if x), "")
            hsl = m.get("hsl_version", "none")
            if not linear and config == "ipopt":
                linear = "MA57" if hsl != "none" else "MUMPS"           # as its configuration chooses it
            if linear.startswith("MA") and hsl != "none":
                linear += f" (HSL {hsl})"
            if own:
                linear = "its own Cholesky" if "condensed" in config else "its own LDLᵀ"        # the condensed system is positive definite, the augmented one is not
            threads = m.get("threads") or m.get("blas_threads", "")
            device = (re.sub(r"^NVIDIA | Blackwell| Server Edition| Generation", "", m["gpu_name"]) if m.get("gpu_name") else
                      (f'{threads} thread{"" if threads == "1" else "s"} of ' if threads else "") + re.sub(r"\(R\)|\(TM\)| \d+-Core Processor", "", m["cpu_model"]) if m.get("cpu_model") else "")
            version = f' {m["ipopt_version"]}' if config == "ipopt" and m.get("ipopt_version") and m["ipopt_version"] not in label else ""
            return modeling, label + version, linear, device
    return "", label, "", ""


def description(parts):
    """`describe` as one text: modeling system + solver + linear solver, device."""
    return ", ".join(x for x in (" + ".join(x for x in parts[:3] if x), parts[3]) if x)


def solved(r):
    return r is not None and r.get("status") in SOLVED


def score(r):
    t = num(r.get("t_total"))
    return min(t, WALL) if solved(r) and math.isfinite(t) else WALL


def sgm(times):
    return math.exp(sum(math.log(t + SHIFT) for t in times) / len(times)) - SHIFT if times else math.nan


def letter(r):
    s = r.get("status", "")
    return ("ok" if s == "1" else "a" if s == "2" else "t" if s in ("-100", "7") else "i" if s == "6" else "e" if s == "-101" else "r" if s == "-102" else "f")


def name_of(config, labels):
    return labels.get(config, config)


# a set's name, as result files start with it: letters, or one of these, whose first word is another set's
SET_NAME = "(?:acopf_api|acopf_sad|[a-z]+)"


def variant_of(config, base):
    """Whether `config` is the configuration `base` or a variant of it: `a_b_...`, or `a..._b` where `a`,
    the solver's name, goes on (another version of the solver)."""
    solver, _, rest = base.partition("_")
    name = re.escape(base) if not rest else f"{re.escape(solver)}[a-z0-9]*_{re.escape(rest)}"
    return re.fullmatch(f"{name}(_[a-z0-9_]+)?", config) is not None


ALL = "All_devices"     # in place of a machine's name, for one table over the machines of all columns


class Columns:
    """The columns of a page: `(label, root, config)` each, a run's configuration, or that of several runs
    with a root for each, whose sets are then rows of one table (Sungho); the first is what the
    others' ratios are to. `apart`: groups of configurations that are not to be compared with each other
    (Sungho): all are columns of one table, as on MadNLP's pages (Sungho), and each one's ratio is to the first
    column of its own group.
    `renamed`: former names of configurations, `{old: new}`; everything here has the new ones.
    `total`: a last row of the summary, over all the sets.
    `kinds`: a word for each of `apart`. `refs`: configurations of a reference solver that ran on another machine:
    such a column stands beside the others on each of their machines, belongs to every group and has no ratio, and an
    instance whose numbers of variables or constraints differ in its run has no result there. `large`: the number of
    nonzeros above which the instances have a profile of their own. `together`: where each column has results on one
    machine, and not all on the same, they are one table, over all devices, instead of one for each machine."""

    def __init__(self, cols, sets_order=(), apart=(), renamed={}, total=False, kinds=(), refs=(), large=0, together=False):
        self.total, self.kinds, self.large = total, kinds, large
        same = lambda config: renamed.get(config, config)
        self.former = {}
        for old, new in renamed.items():
            self.former[new] = (*self.former.get(new, ()), old)
        self.cols, self.apart = [(label, root, same(config)) for label, root, config in cols], apart
        self.res = {root: {m: {(s, same(c)): rows for (s, c), rows in files.items()} for m, files in results_of(root).items()} for _, root, _ in cols}
        self.refs = [i for i, c in enumerate(self.cols) if c[2] in refs]
        if len(self.refs) == len(self.cols):
            self.refs = []                  # by itself it is a run as any other
        self.beside, self.left_out = {i: self.reference(i) for i in self.refs}, {}
        for i in self.refs:
            self.keep_same_instances(i)
        self.machines = []
        for r in (self.res[root] for i, (_, root, _) in enumerate(self.cols) if i not in self.refs):
            self.machines += [m for m in r if m not in self.machines]
        self.own = {}                       # of one table over all devices: each column's machine
        if together and len(self.machines) > 1:
            on = {i: [m for m, files in self.res[root].items() if any(c == config for _, c in files)] for i, (_, root, config) in enumerate(self.cols) if i not in self.refs}
            if all(len(m) < 2 for m in on.values()):
                self.own, self.machines = {i: m[0] for i, m in on.items() if m}, [ALL]
        found = {s for r in self.res.values() for files in r.values() for (s, _) in files}
        self.sets = sorted(found, key=lambda s: (sets_order.index(s) if s in sets_order else 99, s))

    def reference(self, i):
        """`{set: {case: row}}` of reference column `i`, of whatever machine it ran on."""
        _, root, config = self.cols[i]
        return {s: dict(rows) for files in self.res[root].values() for (s, c), rows in files.items() if c == config}

    def keep_same_instances(self, i):
        """Take the instances out of reference column `i` whose size is not that of the other columns."""
        sizes = {}
        for k, (_, root, config) in enumerate(self.cols):
            for files in self.res[root].values() if k not in self.refs else ():
                for s in self.beside[i]:
                    for case, r in (files.get((s, config)) or {}).items():
                        if num(r.get("nvar")) > 0:          # 0 or none where the model was not built
                            sizes.setdefault((s, case), (num(r["nvar"]), num(r.get("ncon"))))
        for s, rows in self.beside[i].items():
            for case in [c for c, r in rows.items() if (s, c) in sizes and num(r.get("nvar")) > 0 and (num(r["nvar"]), num(r.get("ncon"))) != sizes[s, c]]:
                del rows[case]
                self.left_out.setdefault(s, set()).add(case)

    def group(self, i):
        """Which of `apart` column `i` is in, or -1."""
        return next((g for g, configs in enumerate(self.apart) if any(variant_of(self.cols[i][2], c) for c in configs)), -1)

    def machine_of(self, i, machine):
        """The machine of column `i` in the table of `machine`, which may be that of all devices."""
        return self.own.get(i, "") if machine == ALL else machine

    def rows(self, machine, set_):
        return [self.beside[i].get(set_) if i in self.refs else self.res[root].get(self.machine_of(i, machine), {}).get((set_, config)) for i, (_, root, config) in enumerate(self.cols)]

    def common(self, machine, set_):
        """The instances every column with results for the set has a row for (strict intersection)."""
        have = [rows for rows in self.rows(machine, set_) if rows is not None]
        return sorted(set.intersection(*(set(r) for r in have))) if have else []


def summary_table(cols, machine):
    out = []
    here = [i for i, c in enumerate(cols.cols) if any(cols.rows(machine, s)[i] is not None for s in cols.sets)]
    if all(i in cols.refs for i in here):
        return ""
    out.append('<div class="wide"><table class="table table-sm summary"><thead><tr><th rowspan="2">set</th>'
               '<th rowspan="2" title="instances every column has a result for, out of all">instances</th>')
    out.extend(f'<th colspan="{2 if i in cols.refs else 3}" class="g">{e(cols.cols[i][0])}</th>' for i in here)
    out.append("</tr><tr>" + "".join('<th class="g">solved</th><th>SGM (s)</th>' + ("" if i in cols.refs else "<th>×</th>") for i in here) + "</tr></thead><tbody>")
    def cells(rows_of):
        """The cells of each column `i` for its results `rows_of[i]`, None where it has none."""
        first = {}
        for i in here:
            rows = rows_of[i]
            if rows is None:
                out.append('<td class="g"></td><td></td>' + ("" if i in cols.refs else "<td></td>"))
                continue
            g = sgm([score(r) for r in rows])
            if i in cols.refs:
                out.append(f'<td class="g">{sum(map(solved, rows))}</td><td>{f"{g:.2f}" if rows else "–"}</td>')
                continue
            first_ = first.setdefault(cols.group(i), g)
            ratio = g / first_ if first_ and math.isfinite(g) else math.nan
            out.append(f'<td class="g">{sum(map(solved, rows))}</td><td>{g:.2f}</td><td>{ratio:.2f}</td>' if rows else
                       '<td class="g">0</td><td>–</td><td>–</td>')
        out.append("</tr>")
    every, size, shown = {i: [] for i in here}, 0, 0
    for set_ in cols.sets:
        per = cols.rows(machine, set_)
        if all(per[i] is None for i in here):
            continue
        common = cols.common(machine, set_)
        total = len(set().union(*(set(p) for p in per if p is not None)))
        out.append(f'<tr><td><a href="{e(set_)}.html">{e(set_)}</a></td><td>{len(common)}/{total}</td>')
        cells({i: None if per[i] is None else [per[i][k] for k in common] for i in here})
        shown += 1
        if all(per[i] is not None for i in here):       # the total is over what every column has
            size += total
            for i in here:
                every[i] += [per[i][k] for k in common]
    if cols.total and shown > 1:
        out.append(f'<tr class="fw-bold"><td>all</td><td>{len(every[here[0]])}/{size}</td>')
        cells(every)
    out.append("</tbody></table></div>")
    return "".join(out)


# What a performance profile compares (Dolan and More), as on MadNLP's pages (src/site.jl): `(key, title,
# value of a solved instance's row)`, a time below 1 ms counting as 1 ms and no iteration as one.
METRICS = (("time", "Wall time", lambda r: max(num(r.get("t_total")), 1e-3)), ("iterations", "Iterations", lambda r: max(num(r.get("iters")), 1.0)))
COLORS = [f"var(--s{i})" for i in (1, 2, 3, 4, 8, 6, 7, 5)]
# a solver's color in every profile (Sungho), one that is read on a light page and on a dark one, and its dashes: of its
# column on the augmented system, on the condensed one, and of further columns of it
LINES = {"madfuse": ("#2a78d6", ("", "10 4", "5 3", "14 3 5 3")), "madnlp": ("#d4541a", ("2.5 3.5", "10 3 2.5 3", "6 2 2 2", "2 6")), "ipopt": ("#2e8b3d", ("1.5 3 7 3",))}

MORE = [f"var(--s{i})" for i in (4, 5, 7, 3, 8)]        # for further columns of one solver: those of the palette that look like none of LINES


def lines_of(cols, part):
    """`{column: (color, dash)}` of the curves of columns `part`."""
    out, taken = {}, {}
    for k, i in enumerate(part):
        config = cols.cols[i][2]
        color, dashes = next((v for name, v in LINES.items() if config.startswith(name)), (COLORS[k % len(COLORS)], ("",)))
        mine = taken.setdefault(color, [])
        first = dashes[min("condensed" in config, len(dashes) - 1)]
        dash = first if first not in mine else next((d for d in dashes[2:] if d not in mine), None)
        if dash is None:            # more columns of one solver than it has dashes, as on many devices: a color of its own
            color, dash = next(((c, d) for d in dashes for c in MORE if d not in taken.get(c, ())), (MORE[0], first))
            mine = taken.setdefault(color, [])
        mine.append(dash)
        out[i] = (color, dash)
    return out


def swatch(color, dash):
    return f'<svg viewBox="0 0 36 4" aria-hidden="true"><path d="M0 2h36" stroke-width="2.5" style="stroke:{color}"' + (f' stroke-dasharray="{dash}"' if dash else "") + "/></svg>"


def profile(rows, value):
    """The performance profile of each column for its results `rows[i]` on the same instances: the sorted
    ratios to the best of the columns where it solved the instance. An instance it did not solve has no ratio
    and still counts in the share, also when none did; columns that are equally good are all the best."""
    out = [[] for _ in rows]
    for results in zip(*rows):
        values = [value(r) if solved(r) else math.nan for r in results]
        best = min((v for v in values if math.isfinite(v)), default=None)
        for i, v in enumerate(values):
            if math.isfinite(v):
                out[i].append(v / best)
    return [sorted(r) for r in out]


def nonzeros(r):
    """Of the Jacobian and the Hessian."""
    return sum(x for x in (num(r.get("nnzj")), num(r.get("nnzh"))) if math.isfinite(x))


def profiles(cols, machine, sets):
    """The profiles of a machine's results for `sets`: `(number of instances, [(key, title, columns, ratios, its number of
    instances)])`, over the instances that every column has a result for. Of each group of `apart` by itself, with the
    references, and of all; the time also over the instances with more than `cols.large` nonzeros."""
    here = [i for i in range(len(cols.cols)) if any(cols.rows(machine, s)[i] is not None for s in sets)]
    rows = {i: [] for i in here}
    for s in sets:
        per = cols.rows(machine, s)
        if all(per[i] is not None for i in here):
            for k in cols.common(machine, s):
                for i in here:
                    rows[i].append(per[i][k])
    if len(here) < 2 or not rows[here[0]]:
        return 0, []
    groups, refs = {}, [i for i in here if i in cols.refs]
    if len(refs) == len(here):
        return 0, []
    for i in here:
        if i not in refs:
            groups.setdefault(cols.group(i), []).append(i)
    shown = [(cols.kinds[g] if 0 <= g < len(cols.kinds) else "other", part + refs) for g, part in sorted(groups.items()) if len(part) > 1] if len(groups) > 1 else []
    shown.append(("all", here))
    n = len(rows[here[0]])
    # the size that the others have for it: a reference's model may count entries twice
    big = [k for k in range(n) if max((nonzeros(rows[i][k]) for i in here if i not in refs), default=0) > cols.large] if cols.large else []
    out = []
    for kind, part in shown:
        name = lambda title: title if kind == "all" and len(shown) == 1 else f"{title}, {kind}"
        out += [(f"{key}-{kind}", name(title), part, profile([rows[i] for i in part], value), n) for key, title, value in METRICS]
        if 0 < len(big) < n:
            key, title, value = METRICS[0]
            out.append((f"{key}-large-{kind}", f"{name(title)}, the {len(big)} with more than {cols.large:,} nonzeros", part, profile([[rows[i][k] for k in big] for i in part], value), len(big)))
    return n, out


def profile_steps(ratios, n):
    """`[(tau, share within tau)]` of a curve, a point where it steps."""
    return [(t, (k + 1) / n) for k, t in enumerate(ratios) if k + 1 == len(ratios) or ratios[k + 1] != t]


def profile_csv(labels, n, ratios):
    """A profile as a table: a row for each tau at which a curve steps, with the share of each column there."""
    at = [dict(profile_steps(r, n)) for r in ratios]
    quoted = lambda l: '"' + l.replace('"', '""') + '"' if re.search('[",]', l) else l
    out, last = [",".join(["tau", *map(quoted, labels)])], [0.0] * len(ratios)
    for t in sorted({1.0}.union(*at)):
        last = [a.get(t, v) for a, v in zip(at, last)]
        out.append(",".join([repr(t), *(f"{v:.6f}" for v in last)]))
    return "\n".join(out) + "\n"


def profile_svg(title, labels, lines, n, ratios):
    """src/site.jl `profile_svg`, whose script (report.js) reads the values under the pointer from `data-c`."""
    w, h, left, right, top, bottom = 460, 300, 42, 26, 10, 44
    xmax = min(max(math.ceil(math.log2(max([2.0, *(r[-1] for r in ratios if r)]))), 1), 12)
    X = lambda t: left + (w - left - right) * min(math.log2(t), xmax) / xmax
    Y = lambda f: top + (h - top - bottom) * (1 - f)
    data = {"w": w, "l": left, "r": w - right, "x": xmax, "n": n, "s": [[e(l), c, [round(t, 3) for t in r]] for l, (c, _), r in zip(labels, lines, ratios)]}
    out = [f'<div class="tip"></div><svg viewBox="0 0 {w} {h}" role="img" aria-label="{e(title)}" data-c="{e(json.dumps(data, separators=(",", ":")))}">']
    for f in (0, 0.25, 0.5, 0.75, 1):
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{Y(f)}" y2="{Y(f)}" class="grid"/><text x="{left - 6}" y="{Y(f) + 5}" text-anchor="end">{round(100 * f)}%</text>')
    for k in range(0, xmax + 1, math.ceil(xmax / 5)):
        out.append(f'<text x="{X(2.0 ** k):.1f}" y="{h - bottom + 18}" text-anchor="middle">{2 ** k}×</text>')
    out.append(f'<text x="{(left + w - right) / 2}" y="{h - 5}" text-anchor="middle">within this factor of the best</text><line class="x" y1="{top}" y2="{h - bottom}" style="display:none"/>')
    for label, (c, dash), r in zip(labels, lines, ratios):
        d, y = f"M{X(1)} {Y(0)}", f"{Y(0):.1f}"
        for t, f in profile_steps(r, n):
            x, now = f"{X(t):.1f}", f"{Y(f):.1f}"
            if now != y:         # a step is drawn once it can be seen
                d, y = d + f"H{x}V{now}", now
        out.append(f'<path d="{d}H{w - right}" fill="none" style="stroke:{c}" stroke-width="2" stroke-linejoin="round"' + (f' stroke-dasharray="{dash}"' if dash else "") + f' data-col="{e(label)}"/>')
    return "".join(out) + "</svg>"


def profiles_section(cols, machine, sets, where):
    """The profiles of a machine's results for `sets`, each with its table at `profiles/<machine>/<where>/`."""
    n, found = profiles(cols, machine, sets)
    if not found:
        return ""
    line = lines_of(cols, max((part for _, _, part, *_ in found), key=len))
    out = [f'<h3 class="h5">Performance profiles</h3><p class="m">Over the {n} instances that every column has a result for. A curve gives the share of them solved within a factor of the best column of the same plot; '
           'an instance that a column did not solve is never within, also when none solved it. Click the line beside a name to change its color.'
           + (f" Nonzeros are those of the Jacobian and the Hessian." if any("-large-" in key for key, *_ in found) else "") +
           '</p><div class="wide"><table class="table table-sm curves"><thead><tr><th class="s">curve</th><th class="s">modeling system</th><th class="s">linear solver</th><th class="s">device</th></tr></thead><tbody>'
           + "".join(f'<tr><td class="s"><span class="key" data-col="{e(cols.cols[i][0])}">{swatch(*c)}{e(solver_)}</span></td>' + "".join(f'<td class="s">{e(x or "–")}</td>' for x in (modeling, linear, device)) + "</tr>"
                     for i, c in line.items() for modeling, solver_, linear, device in [describe(cols, i, machine)]) + '</tbody></table></div><div class="profiles">']
    for key, title, part, ratios, n in found:
        out.append(f'<div class="prof"><p><b>{e(title)}</b> <a class="m" href="profiles/{e(machine)}/{e(where)}/{key}.csv">CSV</a></p>'
                   + profile_svg(f"{title}: performance profile", [cols.cols[i][0] for i in part], [line[i] for i in part], n, ratios) + "</div>")
    return "".join(out) + "</div>"


def profile_file(cols, path):
    """The table at `profiles/<machine>/<set, or all>/<key>.csv`, or None."""
    m = re.fullmatch(rf"profiles/({NAME.pattern})/({SET_NAME})/([a-z]+(?:-[a-z]+)+)\.csv", path)
    if not m or m[1] not in cols.machines or m[2] != "all" and m[2] not in cols.sets:
        return None
    _, found = profiles(cols, m[1], cols.sets if m[2] == "all" else [m[2]])
    return next((profile_csv([description(describe(cols, i, m[1])) for i in part], k, ratios) for key, _, part, ratios, k in found if key == m[3]), None)


def reference_lines(cols, i):
    """Where a reference column ran, and how: a line for each machine."""
    out = []
    for r in roots_of(cols.cols[i][1]):
        for machine in cols.res[cols.cols[i][1]]:
            m = meta(r, machine)
            if m:
                version, threads = m.get("ipopt_version", ""), m.get("blas_threads", "")
                out.append(", ".join(x for x in (machine_line(r, machine), version and f"Ipopt {version}", threads and f'{threads} thread{"" if threads == "1" else "s"} a solve') if x))
    return sorted(set(out))


def reference_note(cols):
    """What to know of the reference columns: no ratio, another machine, and the instances that are not the same."""
    if not cols.refs:
        return ""
    names = " and ".join(cols.cols[i][0] for i in cols.refs)
    out = f" {e(names)} ran on another machine, named above, and is a reference for every column, without a ratio."
    if cols.left_out:
        gone = [f"{case} ({s})" for s in cols.sets for case in sorted(cols.left_out.get(s, ()))]
        out += f" Left out of every column's figures, for their numbers of variables or constraints differ in its run: {e(', '.join(gone))}."
    return out


def summary_page(cols):
    if not cols.machines:
        return '<p class="m">No results yet: the nodes are setting up, or none has started.</p>'
    out = []
    note = (f'<p class="m">Over the instances every column has a result for: solved, and the shifted geometric mean of the solve '
            f'time (shift {SHIFT:g} s), a failure counting as the {WALL:g} s limit; × is the mean over the first column\'s'
            + (" of the same KKT system: condensed columns are compared with condensed ones, shifted with shifted." if len({cols.group(i) for i in range(len(cols.cols)) if i not in cols.refs}) > 1 else ".")
            + reference_note(cols) + "</p>")
    for machine in cols.machines:
        if all(all(p is None for p in cols.rows(machine, s)) for s in cols.sets):
            continue
        out.append(f'<h2>{e(machine.replace("_", " "))}</h2>')
        if machine == ALL:
            lines = [f"{label}: {x}" for i, (label, root, _) in enumerate(cols.cols) if i not in cols.refs for x in sorted({machine_line(r, cols.machine_of(i, machine)) for r in roots_of(root)} - {""})]
        else:
            lines = sorted({machine_line(r, machine) for i, (_, root, _) in enumerate(cols.cols) if i not in cols.refs for r in roots_of(root)} - {""})
        lines += [f"{cols.cols[i][0]}: {x}" for i in cols.refs for x in reference_lines(cols, i)]
        if lines:
            out.append('<p class="m">' + "<br>".join(e(x) for x in lines) + "</p>")
        out.append(summary_table(cols, machine) + note + profiles_section(cols, machine, cols.sets, "all"))
        note = ""
    return "".join(out)


BATCH = "batch.csv"     # times of batches: a table of any columns, not rows of instances


def batch_section(roots):
    """The batch times of runs, as the table their program wrote, under each machine's name."""
    out = []
    for root in roots:
        for machine in sorted(os.listdir(root)) if os.path.isdir(root) else ():
            path = os.path.join(root, machine, BATCH)
            if not NAME.fullmatch(machine) or not os.path.isfile(path):
                continue
            with open(path, newline="", errors="replace") as f:
                rows = [r[:30] for _, r in zip(range(1000), csv.reader(f)) if r]
            if len(rows) < 2:
                continue
            line = machine_line(root, machine)
            words = [num(r[k]) != num(r[k]) for k in range(len(rows[0])) for r in rows[1:2] if k < len(r)]
            left = lambda k: ' style="text-align:left"' if k < len(words) and words[k] else ""
            out.append(f'<h2>Batches: {e(machine.replace("_", " "))}</h2>' + (f'<p class="m">{e(line)}</p>' if line else "")
                       + '<div class="scroll"><table class="table table-sm batch"><thead><tr>'
                       + "".join(f"<th{left(k)}>{e(c[:60].replace('_', ' '))}</th>" for k, c in enumerate(rows[0])) + "</tr></thead><tbody>"
                       + "".join("<tr>" + "".join(f"<td{left(k)}>{e(c[:200])}</td>" for k, c in enumerate(r)) + "</tr>" for r in rows[1:])
                       + "</tbody></table></div>")
    return "".join(out)


def set_table(cols, machine, set_):
    per = cols.rows(machine, set_)
    have = [(i, rows) for i, rows in enumerate(per) if rows is not None]
    if not have:
        return ""
    out = []
    out.append('<div class="scroll"><table class="table table-sm table-hover cases"><thead><tr><th class="s" rowspan="2">instance</th>'
               '<th class="s" rowspan="2">nv</th><th class="s" rowspan="2">nc</th>')
    out.extend(f'<th colspan="5" class="l">{e(cols.cols[i][0])}</th>' for i, _ in have)
    out.append("</tr><tr>" + ('<th class="s l">st</th><th class="s">it</th><th class="s">t (s)</th><th class="s">obj</th><th class="s">inf</th>' * len(have))
               + '</tr></thead><tbody></tbody></table><template class="caserows">')
    cases = sorted(set().union(*(set(rows) for _, rows in have)))
    for case in cases:
        r0 = next(rows[case] for _, rows in have if case in rows)
        out.append(f'<tr><td>{e(case)}</td><td>{e(r0.get("nvar", ""))}</td><td>{e(r0.get("ncon", ""))}</td>')
        for _, rows in have:
            r = rows.get(case)
            if r is None:
                out.append('<td class="l">–</td>' + "<td></td>" * 4)
                continue
            lt, t = letter(r), num(r.get("t_total"))
            out.append(f'<td class="l{"" if lt in ("ok", "a") else " fail"}" title="status {e(r.get("status", ""))}">{lt}</td>'
                       f'<td>{e(r.get("iters", ""))}</td><td>{t:.3f}</td><td>{num(r.get("obj")):.6g}</td><td>{num(r.get("primal_feas")):.1e}</td>')
        out.append("</tr>")
    out.append("</template></div>")
    return "".join(out)


def set_page(cols, set_):
    out = []
    for machine in cols.machines:
        table = set_table(cols, machine, set_)
        if table:
            out.append(f'<h2>{e(machine.replace("_", " "))}</h2>' + profiles_section(cols, machine, [set_], set_) + table)
    if not out:
        return '<p class="m">No results for this set yet.</p>'
    return ('<p class="m">nv, nc: variables, constraints. st: ok solved, a solved to the acceptable level, t time limit, i iteration limit, '
            'e not run (the model was not built or the worker failed), r refused (the solver does not take the model), f other failure. it: iterations. t: the solve time. inf: infeasibility.</p>'
            '<input id="filter" placeholder="Filter by name"><label class="only"><input id="failed" type="checkbox">Failures only</label>' + "".join(out))


def tabs(cols, workers=False, raw=False):
    items = ['<a href="index.html">Summary</a>'] + [f'<a href="{e(s)}.html">{e(s)}</a>' for s in cols.sets]
    if workers:
        items.append('<a href="workers.html">Workers</a>')
    return '<nav class="tabs">' + "".join(items) + ('<a class="raw" href="data/">Raw data</a>' if raw else "") + "</nav>"
