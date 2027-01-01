# The benchmark report: a static site with a front page of the machines, the summary table and
# Dolan-Moré performance profiles, a page per set with every instance, and the result files
# and solver logs under `data/`.

# A device has one colour on every page, and this run takes the colour of the device it ran on:
# CPU blue, CUDA green. Its base is orange, Ipopt, the reference, gray, and further configurations
# the next hues in order. Red marks failures only.
# The values, for the light and the dark theme, are in `assets/style.css`.
# The eight hues of the palette (assets/style.css) in the order in which each one added is the
# farthest from those before it, in normal vision and with protanopia and deuteranopia, so that a
# plot of few lines has the most distinct colors (Sungho, 2026-12-02)
# (`--s8` with its value too, for a page read with a cached style.css from before it)
const COLORS = [i == 8 ? "var(--s8,#e34948)" : "var(--s$i)" for i in (1, 2, 3, 4, 8, 6, 7, 5)]
const REFERENCE_COLOR = "var(--ref)"
device_color(device) = device == "cuda" ? "var(--s3)" : device == "amdgpu" ? "var(--s5)" : "var(--s1)"

const SET_TITLES = Dict("acopf" => "ACOPF", "cops" => "COPS", "cutest" => "CUTEst", "mittelmann" => "Mittelmann")


escape_html(s) = replace(string(s), "&" => "&amp;", "<" => "&lt;", ">" => "&gt;", "\"" => "&quot;", "'" => "&#39;")

function status_name(code)
    code == KILLED_STATUS && return "killed at the limit"
    code == ERROR_STATUS && return "not run: the model could not be built (a download failed, say) or the worker failed; not a result of the solver"
    code == SOLVE_SUCCEEDED && return "solved"
    code == SOLVED_TO_ACCEPTABLE_LEVEL && return "solved to acceptable level"
    return get(STATUS_NAMES, code, "status $code")
end

# The letter of an outcome in the instance tables, as in Hans Mittelmann's tables.
# The instances of a run that could not be run at all (the model not built, the worker failed), per
# set: not results of the solver, so a report says so above everything else.
function not_run(cand, own)
    out = Dict{String, Vector{String}}()
    for ((device, set, config), rows) in cand.rows, (case, r) in rows
        (device, set, config) in own && r.status == ERROR_STATUS && push!(get!(out, set, String[]), case)
    end
    return out
end
not_run_note(errors) = isempty(errors) ? "" : "<div class=\"alert alert-warning\">" *
    "$(sum(length, values(errors))) instance(s) could not be run: the model was not built (a download failed, say) or the worker failed. " *
    "They are not results of the solver; they show as <b>e</b> and count as failures in the means until they are run again. " *
    join(["$(escape_html(set)): " * join(escape_html.(sort(cases)), ", ") for (set, cases) in sort!(collect(errors))], "; ") * ".</div>"

function status_letter(code)
    code == SOLVE_SUCCEEDED && return "ok"
    code == SOLVED_TO_ACCEPTABLE_LEVEL && return "a"
    (code == KILLED_STATUS || code == MAXIMUM_WALLTIME_EXCEEDED) && return "t"
    code == MAXIMUM_ITERATIONS_EXCEEDED && return "i"
    code == ERROR_STATUS && return "e"
    return "f"
end

# The columns of a report: one per solver and configuration of a side.
struct Side
    label::String
    color::String
    key::Tuple{String, String}   # device, configuration
    base::Bool
end

# Per device the columns are Ipopt, the base and the current results.
# A run added for comparison sits in the base results under the configuration "cmp:<label>:<config>";
# its label ends in † when it ran on another machine, whose times are not comparable.
untimed(label) = occursin("†", label)
device_name(device) = device == "cpu" ? "CPU" : device == "cuda" ? "GPU" : uppercase(device)
is_reference(s) = s.key[2] == "ipopt"
# a column of this run itself, not the base, the Ipopt reference or another run compared with it
is_own(s) = !s.base && !is_reference(s) && !startswith(s.key[2], "cmp:")

function report_sides(cand, base; own = "current")
    # a column is named by its solver, not by its configuration (whose options are in the table of
    # solvers), unless a run has several configurations on one device
    several = Set(d for d in unique!([k[1] for k in keys(cand.rows)]) if length(unique!([k[3] for k in keys(cand.rows) if k[1] == d && k[3] != "ipopt"])) > 1)
    suffix(key) = key[2] == "default" || key[1] ∉ several ? "" : " " * key[2]
    cmp(key) = match(r"^cmp:(.*):([^:]*)$", key[2])
    label(key, name) = key[2] == "ipopt" ? "Ipopt" : cmp(key) !== nothing ? cmp(key)[1] : name * suffix(key)
    keys_of(rs) = rs === nothing ? [] : sort!(unique!([(k[1], k[3]) for k in keys(rs.rows)]); by = k -> (k[1] != "cpu", k))
    # the runs beside a report in the order it gives them (Sungho, 2026-12-02), each with its devices
    given(k) = (c = cmp(k); c === nothing ? 0 : something(findfirst(==(c[1]), COLUMN_ORDER), length(COLUMN_ORDER) + 1))
    sides = [(label(k, "master"), k, true) for k in sort(keys_of(base); by = k -> (given(k), k[1] != "cpu", k)) if k[2] != "ipopt"]
    # a report names its first run's column itself, without the configuration's name
    append!(sides, [(own == "current" ? label(k, own) : k[2] == "ipopt" ? "Ipopt" : own, k, false) for k in keys_of(cand)])
    # Ipopt first, then a report's own run before the runs beside it
    sort!(sides; by = s -> (s[2][2] != "ipopt", startswith(s[2][2], "cmp:")))
    # every line its own color, in order: a plot shows every solver of every device, so a run's
    # host and GPU lines, which share its name, must not share a color
    drawn = [(l, k) for (l, k, _) in sides if l != "Ipopt"]
    color(l, k) = l == "Ipopt" ? REFERENCE_COLOR : COLORS[mod1(findfirst(==((l, k)), drawn), length(COLORS))]
    # the device is part of a solver's name, so that host and GPU solvers sit side by side (Sungho)
    named(l, k) = l * " (" * (k[2] == "ipopt" ? "CPU" : device_name(k[1])) * ")"
    return [Side(named(l, k), color(l, k), k, b) for (l, k, b) in sides]
end

side_rows(side, cand, base, set) = get((side.base ? base : cand).rows, (side.key[1], set, side.key[2]), Dict{String, Any}())

# Every solver on a device's pages is held to that device's limit on a solve, also in runs from
# before it (run with a longer one): a longer solve counts as stopped at the limit. The result
# files are left as they were. The limit is the benchmark's, 600 s on the host and on a GPU alike
# (Sungho, 2026-11-15; 1800 s from 2026-11-08); a run that states a lower one (`wall_limit_s`) is
# held to that.
const CPU_WALL = 600.0
const GPU_WALL = 600.0
function device_walls(root, wall)
    stated = Dict{String, Float64}()
    for (dir, _, files) in walkdir(root), file in files
        endswith(file, ".meta.toml") || continue
        meta = TOML.parsefile(joinpath(dir, file))
        limit, device = get(meta, "wall_limit_s", nothing), get(meta, "device", nothing)
        (limit isa Real && limit > 0 && device in DEVICES) && (stated[device] = min(get(stated, device, Inf), limit))
    end
    return Dict(d => min(get(stated, d, Inf), wall, d == "cpu" ? CPU_WALL : GPU_WALL) for d in DEVICES)
end
device_wall(device, walls) = walls[device]
# A run that asked for another limit among its options (`max_wall_time=7200`) is held to that limit
# instead: it was run with it on purpose (Sungho, 2026-11-28)
function option_wall(options::AbstractString)
    m = match(r"(?:^|,)\s*max_wall_time\s*=\s*([0-9][0-9.eE+-]*)\s*(?:,|$)", options)
    limit = m === nothing ? nothing : tryparse(Float64, m[1])
    return limit !== nothing && isfinite(limit) && limit > 0 ? limit : nothing
end
side_wall(side, cand, base, walls) =
    something(option_wall(get((side.base ? base : cand).options, side.key, "")), device_wall(side_device(side), walls))
capped(rows, wall) = Dict{String, Any}(c => r.t_total > wall ? merge(r, (; status = MAXIMUM_WALLTIME_EXCEEDED, t_total = wall)) : r for (c, r) in rows)
# each solver held to the limit of its own device (Ipopt to the host's)
side_device(side) = side.key[2] == "ipopt" ? "cpu" : side.key[1]
page_rows(side, cand, base, set, device, wall) = capped(side_rows(side, cand, base, set), side_wall(side, cand, base, wall))

# What a performance profile compares, each on its own.
# Each with the count it reads, if any: a solver that never records it (Ipopt counts no
# factorizations here) is left out of that profile, as its zeros would make it the best everywhere.
const PROFILE_METRICS = [
    ("Wall time", r -> max(r.t_total, 1.0e-3), nothing), ("Iterations", r -> max(r.iters, 1), nothing),
    ("Factorizations", r -> max(r.n_fact, 1), :n_fact), ("Linear solves", r -> max(r.n_backsolve, 1), :n_backsolve),
    ("Objective evaluations", r -> max(r.n_obj, 1), :n_obj), ("Gradient evaluations", r -> max(r.n_grad, 1), :n_grad),
    ("Constraint evaluations", r -> max(r.n_con, 1), :n_con), ("Jacobian evaluations", r -> max(r.n_jac, 1), :n_jac),
    ("Hessian evaluations", r -> max(r.n_hess, 1), :n_hess),
]

# Per side the ratios to the best side on the instances that every side has a result for; a
# failure has no ratio.
function profile(rows, value)
    cases = isempty(rows) ? Set{String}() : reduce(intersect, [Set(keys(r)) for r in rows])
    ratios = [Float64[] for _ in rows]
    for case in cases
        times = [solved(r[case]) ? value(r[case]) : Inf for r in rows]
        best = minimum(times)
        isfinite(best) || continue
        for (i, t) in enumerate(times)
            isfinite(t) && push!(ratios[i], t / best)
        end
    end
    return length(cases), sort!.(ratios)
end

function profile_svg(io, title, sides, n, ratios)
    # small enough a canvas that its 14-unit text stays readable on a phone
    w, h, left, right, top, bottom = 460, 300, 42, 26, 10, 44
    xmax = clamp(ceil(log2(maximum(Iterators.flatten(ratios); init = 2.0))), 1, 12)
    X(t) = left + (w - left - right) * min(log2(t), xmax) / xmax
    Y(f) = top + (h - top - bottom) * (1 - f)
    json = join(["[\"$(s.label)\",\"$(s.color)\",[$(join(round.(r; digits = 3), ","))]]" for (s, r) in zip(sides, ratios)], ",")
    print(io, "<div class=\"tip\"></div><svg viewBox=\"0 0 $w $h\" role=\"img\" aria-label=\"$(escape_html(title))\" ")
    print(io, "data-c='{\"w\":$w,\"l\":$left,\"r\":$(w - right),\"x\":$xmax,\"n\":$n,\"s\":[$json]}'>")
    for f in 0:0.25:1
        print(io, "<line x1=\"$left\" x2=\"$(w - right)\" y1=\"$(Y(f))\" y2=\"$(Y(f))\" class=\"grid\"/>")
        print(io, "<text x=\"$(left - 6)\" y=\"$(Y(f) + 5)\" text-anchor=\"end\">$(round(Int, 100f))%</text>")
    end
    step = ceil(Int, xmax / 5)
    for k in 0:step:Int(xmax)
        print(io, "<text x=\"$(X(2.0^k))\" y=\"$(h - bottom + 18)\" text-anchor=\"middle\">$(2^k)×</text>")
    end
    print(io, "<text x=\"$((left + w - right) / 2)\" y=\"$(h - 5)\" text-anchor=\"middle\">within this factor of the best</text>")
    print(io, "<line class=\"x\" y1=\"$top\" y2=\"$(h - bottom)\" style=\"display:none\"/>")
    for (s, r) in zip(sides, ratios)
        d = IOBuffer()
        print(d, "M$(X(1.0)) $(Y(0.0))")
        for (i, t) in enumerate(r)
            print(d, "L$(X(t)) $(Y((i - 1) / n))L$(X(t)) $(Y(i / n))")
        end
        print(d, "L$(w - right) $(Y(length(r) / n))")
        print(io, "<path d=\"$(String(take!(d)))\" fill=\"none\" style=\"stroke:$(s.color)\" stroke-width=\"2\" stroke-linejoin=\"round\" stroke-linecap=\"round\"", is_reference(s) ? " stroke-dasharray=\"6 4\"" : "", " data-col=\"", escape_html(s.label), "\"/>")
    end
    println(io, "</svg>")
    return
end

# The solvers shown for a device: its own, with Ipopt as the reference of every device. MadNLP on
# the host and a solver on a device are never compared.
on_device(sides, device) = sides   # every solver, of every device, on every page

# What a column shows as its name: its label with what it ran, `master 31576532`, `current
# 1b00be2e`, `Ipopt 3.14.19`, a commit linked; set for each report by `set_titles!`.
const TITLES = Dict{String, String}()
title(label) = get(TITLES, label, escape_html(label))
function set_titles!(sides, cand, base, code)
    empty!(TITLES)
    for s in sides
        rev = get((s.base ? base : cand).revs, s.key, "")
        short = something(match(r"([0-9a-f]{8})[0-9a-f]*$", rev), match(r"^(.*)$", rev))[1]
        plain = replace(s.label, r" \((CPU|GPU|[A-Z]+)\)$" => "")   # the label before its device
        name = haskey(COLUMN_REPORTS, plain) ? "<a href=\"../$(escape_html(COLUMN_REPORTS[plain]))/\">$(escape_html(s.label))</a>" : escape_html(s.label)
        isempty(short) && (TITLES[s.label] = name; continue)
        link = occursin(r"^[0-9a-f]{8}$", short) && code !== nothing ? "<a href=\"$code/commit/$short\">$short</a>" : escape_html(short)
        # one name across devices: a label whose devices ran different things lists them
        TITLES[s.label] = haskey(TITLES, s.label) && !occursin(link, TITLES[s.label]) ? TITLES[s.label] * ", " * link : name * " " * link
    end
    return
end
# `data-col`: the column's name, by which report.js keeps the reader's own color for it
key(s) = "<span class=\"key\" data-col=\"$(escape_html(s.label))\"><i style=\"background:$(s.color)\"></i>$(title(s.label))</span>"

function device_profile(io, set, device, sides, cand, base, wall)
    rows = [page_rows(s, cand, base, set, device, wall) for s in sides]
    kept = [i for i in eachindex(sides) if !isempty(rows[i])]
    isempty(kept) && return
    if length(kept) < 2
        println(io, "<p class=\"m\">No profile: there is one solver on this device, and no archived results to compare with.</p>")
        return
    end
    n = length(reduce(intersect, [Set(keys(r)) for r in rows[kept]]))
    println(io, "<p class=\"m\">Over the $n instances that all of them have a result for. A curve gives the share of them solved within a factor of the best. Click the line beside a name to change its color.</p>")
    println(io, "<p>", join([key(s) for s in sides[kept]]), "</p>")
    n > 0 || return
    println(io, "<div class=\"profiles\">")
    for (name, value, field) in PROFILE_METRICS
        # a run on another machine is shown in the times too, marked (Sungho)
        use = field === nothing ? kept : [i for i in kept if any(r -> hasproperty(r, field) && getproperty(r, field) > 0, values(rows[i]))]
        length(use) < 2 && continue
        _, ratios = profile(rows[use], value)
        println(io, "<div class=\"prof\"><p><b>", name, "</b>", length(use) < length(kept) ? " <span class=\"m\">(not every solver counts these)</span>" : "", "</p>")
        profile_svg(io, "$name profile of $set on $device", sides[use], length(reduce(intersect, [Set(keys(r)) for r in rows[use]])), ratios)
        println(io, "</div>")
    end
    any(i -> untimed(sides[i].label), kept) && println(io, "<p class=\"m\">† ran on another machine: its times are of different hardware.</p>")
    println(io, "</div>")
    return
end

# The banner of every page: the site, where this page is in it, and a line about what is shown.
function banner(home, trail, line = "", menus = "")
    # the MadSuite logo (madsuite-org/madsuite-logos, its white wordmark for the dark header), beside the site's files as index.html is
    logo = replace(home, r"index\.html$" => "madsuite-logo.svg")
    return "<header class=\"site\"><div class=\"container\"><a class=\"brand\" href=\"/\"><img src=\"$logo\" alt=\"MadSuite\" class=\"logo\"> benchmarks</a><span class=\"trail\"><a href=\"$home\">MadNLP</a></span>$trail<nav class=\"app\"><details class=\"menu\"><summary aria-label=\"Menu\">☰</summary><div><a href=\"/queue/\">Sign in</a><button id=\"theme\" type=\"button\">Light or dark</button></div></details></nav></div></header>" *
        "<div class=\"bar\"><div class=\"container\"><div class=\"line\">$line</div>$menus</div></div>"
end
# a time in UTC (`2026-11-10T13:30:02Z`), shown in the reader's own time zone by report.js (Sungho)
local_time(t) = occursin(r"^\d{4}-\d\d-\d\dT\d\d:\d\d", t) ? "<time class=\"lt\" datetime=\"$(escape_html(t))\">$(escape_html(replace(first(t, 16), "T" => " "))) UTC</time>" : escape_html(t)
# code that is not a commit of the repository (Sungho): local code, or a fork's pull request, marked
# wherever its run shows; the app names such a run "Local: ..." or "Fork: ..."
origin_badge(title) = startswith(title, "Local:") ? "<span class=\"origin\" title=\"code from the creator's machine, not on GitHub: not reproducible by others\">local code</span> " :
    startswith(title, "Fork:") ? "<span class=\"origin\" title=\"a pull request from a fork\">fork</span> " : ""
state_badge(state) = "<span class=\"state $(state == "running" ? "on" : "off")\">$(escape_html(state))</span>"

# A run that says it is running but has not written for an hour has stopped without saying so (its
# job was killed): the list says stalled rather than running.
const STALLED_AFTER = 3600.0
shown_state(r) = r.state == "running" && hasproperty(r, :mtime) && time() - r.mtime > STALLED_AFTER ? "stalled" : r.state

# Every page has the same shell, and shares `style.css` and `report.js` at `assets`.
function page(path, title, content, bar; refresh = false, assets = ".")
    tmp = path * ".tmp"
    write(
        tmp, "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><meta name=\"robots\" content=\"noindex, nofollow\">",
        refresh ? "<meta name=\"live\" content=\"1\">" : "",
        "<title>", escape_html(title), "</title><link rel=\"icon\" href=\"", assets, "/favicon.ico\" sizes=\"any\"><link rel=\"icon\" type=\"image/png\" href=\"", assets, "/favicon-512.png\"><script src=\"", assets, "/theme.js\"></script><link rel=\"stylesheet\" href=\"", assets, "/bootstrap.min.css\"><link rel=\"stylesheet\" href=\"", assets, "/style.css\"><body><div id=\"live\">",
        bar, "<main class=\"container\">", content, "</main></div><script src=\"", assets, "/report.js\"></script></body></html>\n",
    )
    chmod(tmp, 0o644)
    mv(tmp, path; force = true)
    return
end

# The head of a table of Hans Mittelmann's benchmarks, per set: the scaled shifted geometric mean,
# with the reference solver at 1, and the instances solved, over the instances all solvers have run.
# The problems of a set: all those that any solver on any device has reported. The Ipopt
# reference holds the whole set, so this is short of it only where there is no reference.
function set_size(cand, base, set)
    cases = Set{String}()
    for rs in (cand, base)
        rs === nothing && continue
        foreach(k -> k[2] == set && union!(cases, keys(rs.rows[k])), keys(rs.rows))
    end
    return length(cases)
end

function solver_table(io, sides, cand, base, code)
    info(s, field) = get(getfield(s.base ? base : cand, field), s.key, "–")
    revision(s) = code === nothing ? escape_html(info(s, :revs)) : replace(escape_html(info(s, :revs)), r"\b[0-9a-f]{8,40}\b" => c -> "<a href=\"$code/commit/$c\">$c</a>")
    # each column's configuration and the options it was given: kept out of the column's name
    config(s) = (m = match(r"^cmp:.*:([^:]*)$", s.key[2]); m === nothing ? s.key[2] : m[1])
    println(io, "<div class=\"wide\"><table class=\"table table-sm\"><thead><tr><th>solver</th><th class=\"l\">device</th><th class=\"l\">configuration</th><th class=\"l\">options</th><th class=\"l\">revision</th><th class=\"l\">benchmark</th></tr></thead><tbody>")
    for s in sides
        options = info(s, :options)
        println(io, "<tr><td>", key(s), "</td><td class=\"l\">", device_tag(s.key[2] == "ipopt" ? "cpu" : s.key[1]), "</td><td class=\"l\">", escape_html(config(s)),
                "</td><td class=\"l\">", options == "–" ? "–" : "<code>" * escape_html(options) * "</code>", "</td><td class=\"l\">", revision(s), "</td><td class=\"l\">", escape_html(info(s, :harness)), "</td></tr>")
    end
    println(io, "</tbody></table></div>")
    return
end

# One bar per device: how much of its sets has been run.
function progress(io, devices, sets, sides, cand, base, wall; bar_only = false)
    counts = Tuple{Int, Int}[]
    println(io, "<div class=\"tiles\">")
    for device in devices
        # the progress of this run, never of a column it is compared with: its own MadNLP, else (a run
        # of Ipopt alone) its own Ipopt
        candidates = [s for s in sides if s.key[1] == device && is_own(s)]
        isempty(candidates) && (candidates = [s for s in sides if s.key[1] == device && s.key[2] == "ipopt" && !s.base])
        isempty(candidates) && continue
        mine = first(candidates)
        done = solved_count = total = common_count = 0
        for set in sets
            rows = page_rows(mine, cand, base, set, device, wall)
            isempty(rows) && continue
            done += length(rows)
            total += set_size(cand, base, set)
            # what the tile shows is over the instances that every column has, as every table (Sungho)
            others = [page_rows(s, cand, base, set, s.key[1], wall) for s in sides]
            common = reduce(intersect, [Set(keys(r)) for r in others]; init = Set(keys(rows)))
            common_count += length(common)
            solved_count += count(c -> solved(rows[c]), common)
        end
        push!(counts, (done, total))   # the run's own progress, for the list of runs
        share = total == 0 ? 0 : round(Int, 100 * common_count / total)
        if bar_only
            # a report: a bar of how much of the sets every column has, nothing else (Sungho)
            println(io, "<div class=\"statusbar\" title=\"", common_count, " of ", total, " instances in every column\"><i style=\"width:", share, "%\"></i><span>", common_count, "/", total, "</span></div>")
            continue
        end
        println(io, "<div class=\"tile\"><div class=\"m\">", device_tag(device), " ", escape_html(mine.label), "</div><div class=\"big\">", common_count, "<small>/", total, "</small></div>")
        println(io, "<div class=\"meter\"><i style=\"width:", share, "%;background:", device_color(device), "\"></i></div><div class=\"m\">", solved_count, " solved, of the instances every column has</div></div>")
    end
    println(io, "</div>")
    return counts
end

function summary_table(io, blocks, sides, cand, base, wall)
    # a group of columns per solver: Ipopt, the base, current
    labels = unique!([s.label for (set, device) in blocks for s in on_device(sides, device) if !isempty(side_rows(s, cand, base, set))])
    side_of = Dict(s.label => s for s in sides)
    # in the order of the sides: Ipopt, the base or a report's own run, then the runs beside it as given
    sort!(labels; by = l -> findfirst(s -> s.label == l, sides))
    println(io, "<div class=\"wide\"><table class=\"table table-sm summary\"><thead><tr><th rowspan=\"2\">set</th><th rowspan=\"2\" title=\"compared out of the whole set\">problems</th>")
    foreach(l -> print(io, "<th colspan=\"3\" class=\"g\">", title(l), "</th>"), labels)
    print(io, "</tr><tr>")
    foreach(_ -> print(io, "<th class=\"g\">solved</th><th>SGM (s)</th><th>SSGM</th>"), labels)
    println(io, "</tr></thead><tbody>")
    for (set, device) in blocks
        here = Dict(s.label => page_rows(s, cand, base, set, device, wall) for s in on_device(sides, device))
        # over the instances that every column has (Sungho): a column without results here leaves none
        have = [l for l in labels if haskey(here, l)]
        (isempty(have) || all(l -> isempty(here[l]), have)) && continue
        cases = collect(reduce(intersect, [Set(keys(here[l])) for l in have]))
        if isempty(cases)
            print(io, "<tr><td><a href=\"$(page_name(device, set))\">$(get(SET_TITLES, set, set))</a></td><td>0/$(set_size(cand, base, set))</td>")
            foreach(_ -> print(io, "<td class=\"g\"></td><td></td><td></td>"), labels)
            println(io, "</tr>")
            continue
        end
        means = Dict(l => sgm([score_time(here[l][c], side_wall(side_of[l], cand, base, wall)) for c in cases]) + 10 for l in have)
        # Ipopt is the reference where it has run, else the best solver
        ref = findfirst(l -> is_reference(side_of[l]), have)
        scale = ref === nothing ? minimum(values(means)) : means[have[ref]]
        print(io, "<tr><td><a href=\"$(page_name(device, set))\">$(get(SET_TITLES, set, set))</a></td><td>$(all(l -> is_reference(side_of[l]), have) ? 0 : length(cases))/$(set_size(cand, base, set))</td>")
        for l in labels
            if l in have
                # a column of other hardware (†) is computed all the same; its name says so
                @printf(io, "<td class=\"g\">%d</td><td>%.2f</td><td>%.3g</td>", count(c -> solved(here[l][c]), cases), means[l] - 10, means[l] / scale)
            else
                print(io, "<td class=\"g\"></td><td></td><td></td>")
            end
        end
        println(io, "</tr>")
    end
    println(io, "</tbody></table></div>")
    return
end

# How each solver ended on a set, and how it fared by problem size.
function outcome_table(io, sides, rows, total)
    names = ["ok" => "solved", "a" => "acceptable", "t" => "time limit", "i" => "iteration limit", "f" => "other failure", "e" => "not run (error)"]
    println(io, "<div class=\"wide\"><table class=\"table table-sm\"><thead><tr><th>solver</th>")
    foreach(n -> print(io, "<th>", n[2], "</th>"), names)
    println(io, "<th>not run yet</th></tr></thead><tbody>")
    for (s, r) in zip(sides, rows)
        print(io, "<tr><td>", key(s), "</td>")
        foreach(n -> print(io, "<td>", count(x -> status_letter(x.status) == n[1], values(r)), "</td>"), names)
        println(io, "<td>", total - length(r), "</td></tr>")
    end
    println(io, "</tbody></table></div>")
    return
end

function size_table(io, sides, rows)
    println(io, "<div class=\"wide\"><table class=\"table table-sm\"><thead><tr><th>solver</th><th title=\"Jacobian and Hessian nonzeros below 2^18\">small</th><th title=\"from 2^18 to 2^20 nonzeros\">medium</th><th title=\"2^20 nonzeros and above\">large</th></tr></thead><tbody>")
    for (s, r) in zip(sides, rows)
        print(io, "<tr><td>", key(s), "</td>")
        for class in (:small, :medium, :large)
            mine = [x for x in values(r) if size_class(x) == class]
            print(io, "<td>", count(solved, mine), "/", length(mine), "</td>")
        end
        println(io, "</tr>")
    end
    println(io, "</tbody></table></div>")
    return
end

# Where the time goes, over the instances with a breakdown. Ipopt reports none.
function breakdown(io, sides, rows)
    # the linear solver's reordering and symbolic factorization, where the solver times them apart
    # (t_symbolic, part of the linear solver's share): what differs most between machines' CPUs
    println(io, "<div class=\"wide\"><table class=\"table table-sm\"><thead><tr><th>solver</th><th>total (s)</th><th>linear solver</th><th title=\"reordering and symbolic factorization, part of the linear solver\">of which symbolic</th><th>evaluations</th><th>initialization</th><th>other</th></tr></thead><tbody>")
    symbolic(x) = hasproperty(x, :t_symbolic) && x.t_symbolic isa Real && isfinite(x.t_symbolic) ? x.t_symbolic : NaN
    for (s, r) in zip(sides, rows)
        known = [x for x in values(r) if isfinite(x.t_linsolve) && x.t_total > 0]
        isempty(known) && continue
        total = sum(x -> x.t_total, known)
        share(f) = 100 * sum(f, known) / total
        lin, eval, init = share(x -> x.t_linsolve), share(x -> x.t_eval), share(x -> x.t_init)
        timed = [x for x in known if !isnan(symbolic(x))]
        sym = isempty(timed) ? "–" : @sprintf("%.1f%%", 100 * sum(symbolic, timed) / sum(x -> x.t_total, timed))
        @printf(io, "<tr><td>%s</td><td>%.1f</td><td>%.1f%%</td><td>%s</td><td>%.1f%%</td><td>%.1f%%</td><td>%.1f%%</td></tr>\n", key(s), total, lin, sym, eval, init, 100 - lin - eval - init)
    end
    println(io, "</tbody></table></div>")
    return
end

function instance_table(io, set, sides, rows, logs)
    println(io, "<div class=\"scroll\"><table class=\"table table-sm table-hover cases\"><thead><tr><th class=\"s\" rowspan=\"2\">instance</th><th class=\"s\" rowspan=\"2\">nv</th><th class=\"s\" rowspan=\"2\">nc</th>")
    foreach(s -> print(io, "<th colspan=\"12\" class=\"l\">", title(s.label), "</th>"), sides)
    print(io, "</tr><tr>")
    foreach(_ -> print(io, "<th class=\"s l\">st</th><th class=\"s\">it</th><th class=\"s\">t (s)</th><th class=\"s\">obj</th><th class=\"s\">inf</th><th class=\"s\">nfac</th><th class=\"s\">nsol</th><th class=\"s\">nf</th><th class=\"s\">ng</th><th class=\"s\">nc</th><th class=\"s\">nj</th><th class=\"s\">nh</th>"), sides)
    # the rows in a <template> beside the table, which the browser parses without laying out them all:
    # report.js shows them a page at a time (a CUTEst report has 100,000 cells, which froze it)
    println(io, "</tr></thead><tbody></tbody></table><template class=\"caserows\">")
    for case in sort!(collect(reduce(union, [Set(keys(r)) for r in rows]; init = Set{String}())))
        any_row = first(r[case] for r in rows if haskey(r, case))
        print(io, "<tr><td>", escape_html(case), "</td><td>", any_row.nvar, "</td><td>", any_row.ncon, "</td>")
        for (s, r) in zip(sides, rows)
            if !haskey(r, case)
                print(io, "<td class=\"l\">–</td>", "<td></td>"^11)
                continue
            end
            row = r[case]
            link = s.base ? nothing : get(logs, (s.key[1], set, case, s.key[2]), nothing)
            print(io, "<td class=\"l", solved(row) ? "" : " fail", "\" title=\"", status_name(row.status), "\">", link === nothing ? status_letter(row.status) : "<a href=\"$link\">$(status_letter(row.status))</a>", "</td><td>", row.iters, "</td>")
            # where the instance ran, when a run's nodes differ
            hasproperty(row, :machine) ? @printf(io, "<td title=\"on %s: not the machine of the other results\">%.3f<sup>m</sup></td>", escape_html(row.machine), row.t_total) : @printf(io, "<td>%.3f</td>", row.t_total)
            @printf(io, "<td>%.6g</td><td>%.1e</td>", row.obj, row.primal_feas)
            foreach(n -> print(io, "<td>", n, "</td>"), (row.n_fact, row.n_backsolve, row.n_obj, row.n_grad, row.n_con, row.n_jac, row.n_hess))
        end
        println(io, "</tr>")
    end
    println(io, "</template></div>")
    return
end

# What every worker is on.
function workers_page(site, root, bar, assets)
    io = IOBuffer()
    println(io, "<h1>Worker status</h1>")
    for dir in sort!(readdir(root; join = true))
        file = joinpath(dir, "summary.md")
        isfile(file) || continue
        m = match(r"^```\n(.*?)\n```"s, read(file, String))
        m === nothing && continue
        println(io, "<h2>", escape_html(basename(dir)), "</h2>")
        # a job run on several machines has the status of each, under `node <name>:` lines
        workers, node, nodes = String[], "", false
        for line in split(m[1], '\n')
            n = match(r"^node (.+):$", line)
            n === nothing || (node = n[1]; nodes = true; continue)
            w = match(r"worker (\d+): (\S+) (\S*) for (\d+) s, ([\d.]+) GB", line)
            if w === nothing
                println(io, "<p class=\"m\">", isempty(node) ? "" : escape_html(node) * ": ", escape_html(strip(line)), "</p>")
            else
                push!(workers, "<tr>" * (nodes ? "<td class=\"l\">$(escape_html(node))</td>" : "") * "<td>$(w[1])</td><td class=\"l\">$(escape_html(w[2]))</td><td class=\"l\">$(escape_html(w[3]))</td><td>$(w[4])</td><td>$(w[5])</td></tr>")
            end
        end
        isempty(workers) || println(io, "<div class=\"wide\"><table class=\"table table-sm\"><thead><tr>", nodes ? "<th class=\"l\">node</th>" : "", "<th>worker</th><th class=\"l\">state</th><th class=\"l\">instance</th><th>for (s)</th><th>memory (GB)</th></tr></thead><tbody>", join(workers), "</tbody></table></div>")
    end
    page(joinpath(site, "workers.html"), "Workers", String(take!(io)), bar; refresh = true, assets)
    return
end

page_name(device, set) = "$set.html"     # one page per set, with every device's solvers
device_tag(device) = "<span class=\"tag $device\">$(uppercase(device))</span>"

# The page of a set on a device.
# Links to the published result files of a set, from the pages next to `data/`.
function result_links(site, set)
    links = String[]
    data = joinpath(site, "data")
    isdir(data) || return links
    for machine in filter(d -> isdir(joinpath(data, d)), readdir(data)), file in readdir(joinpath(data, machine))
        (startswith(file, set * "_") && endswith(file, ".csv")) || continue
        path = escape_html("data/$machine/$file")
        push!(links, "<a href=\"$path\">$(escape_html(replace(machine, "_" => " ")))</a>")
    end
    return links
end

function set_page(site, set, device, sides, cand, base, wall, logs, bar; refresh, assets)
    sides = on_device(sides, device)
    rows = [page_rows(s, cand, base, set, device, wall) for s in sides]
    io = IOBuffer()
    println(io, "<h1>", get(SET_TITLES, set, set), "</h1>")
    # this run's instances that could not be run, as on the summary
    mine = unique!([c for (sd, r) in zip(sides, rows) if is_own(sd) for (c, x) in r if x.status == ERROR_STATUS])
    # every table of the page over the instances that all of its columns have (Sungho)
    common = isempty(rows) ? Set{String}() : reduce(intersect, [Set(keys(r)) for r in rows])
    rows = [filter(p -> first(p) in common, r) for r in rows]
    print(io, not_run_note(isempty(mine) ? Dict{String, Vector{String}}() : Dict(set => mine)))
    summary_table(io, [(set, device)], sides, cand, base, wall)
    println(io, "<h2>Outcomes</h2>")
    outcome_table(io, sides, rows, set_size(cand, base, set))
    println(io, "<h2>Solved by problem size</h2>")
    size_table(io, sides, rows)
    println(io, "<h2>Performance profiles</h2>")
    device_profile(io, set, device, sides, cand, base, wall)
    println(io, "<h2>Time breakdown</h2>")
    breakdown(io, sides, rows)
    files = result_links(site, set)
    isempty(files) || println(io, "<p class=\"m\">Result files: ", join(files, ", "), "</p>")
    println(io, "<h2>Instances</h2><p class=\"m\">The $(length(common)) instances that every column has a result for. nv, nc: variables, constraints. st: ok solved, a solved to the acceptable level, t time limit, i iteration limit, f other failure; click it for the solver log. it: iterations. inf: infeasibility. nfac, nsol: factorizations, linear solves. nf, ng, nc, nj, nh: evaluations of the objective, gradient, constraints, Jacobian, Hessian.</p><input id=\"filter\" placeholder=\"Filter by name\"><label class=\"only\"><input id=\"failed\" type=\"checkbox\">Failures only</label>")
    instance_table(io, set, sides, rows, logs)
    here = "href=\"$(page_name(device, set))\""
    page(joinpath(site, page_name(device, set)), "$set: MadNLP benchmarks", String(take!(io)), replace(bar, here => here * " class=\"active\" aria-current=\"page\""); refresh, assets)
    return
end

const MAX_FILE_SIZE = 64 * 2^20

# Whether a solver log shows the restoration phase (an iteration numbered like `12r`). Read once per
# version of a log.
const RESTO = Dict{String, Tuple{Float64, Bool}}()
function went_to_restoration(path)
    (isempty(path) || !isfile(path)) && return nothing
    t = mtime(path)
    haskey(RESTO, path) && RESTO[path][1] == t && return RESTO[path][2]
    resto = occursin(r"^\s*\d+r\s"m, read(path, String))
    RESTO[path] = (t, resto)
    return resto
end

"""
    write_instances(path, rows, log_of)

What a run has for each instance, as JSON, for choosing subsets of the benchmark (the app): per
`device/set/case` and configuration, its size class, whether it is constrained, whether it was solved,
its iterations and whether it went to restoration (from its log, `log_of(key)`; null if unknown).
"""
function write_instances(path, rows, log_of)
    entries = String[]
    for ((device, set, config), cases) in sort!(collect(rows); by = first), (case, r) in sort!(collect(cases); by = first)
        safe_name(case) || continue
        resto = went_to_restoration(log_of((device, set, case, config)))
        push!(entries, "\"$device/$set/$case/$config\":{\"class\":\"$(isfinite(r.nnzj + r.nnzh) ? size_class(r) : "")\",\"constrained\":$(r.ncon > 0),\"solved\":$(solved(r)),\"iters\":$(isfinite(r.iters) ? round(Int, r.iters) : "null"),\"resto\":$(resto === nothing ? "null" : resto)}")
    end
    write_atomic(path, "{", join(entries, ","), "}\n")
    return
end

# Bring `data/` up to date with the result directories, and index the solver logs.
function sync_data(site, root)
    logs = Dict{Tuple{String, String, String, String}, String}()
    # a job run on several machines shows all of their results, so links all of their logs
    chosen = startswith(basename(normpath(root)), "run-x") ? Dict{String, String}() : current_machines(root)
    for dir in sort!(readdir(root))
        source = joinpath(root, dir)
        isdir(source) || continue
        device = nothing
        for (path, _, files) in walkdir(source), file in files
            from = joinpath(path, file)
            # the files of a run are public: only the kinds a run writes, and no links out of it
            (islink(from) || !occursin(r"\.(csv|toml|txt|md)$", file) || filesize(from) > MAX_FILE_SIZE) && continue
            relative = relpath(from, root)
            to = joinpath(site, "data", relative)
            if !isfile(to) || mtime(to) < mtime(from)
                mkpath(dirname(to))
                # a solver log carries terminal colours
                endswith(file, ".txt") ? write(to, replace(read(from, String), r"\e\[[0-9;]*m" => "")) : cp(from, to; force = true)
                chmod(to, 0o644)
            end
            endswith(file, ".meta.toml") && device === nothing && (device = read_meta(from[1:(end - 10)])["device"])
        end
        logdir = joinpath(source, "logs")
        # the logs of the machine whose results are shown
        (device === nothing || !isdir(logdir) || get(chosen, device, normpath(source)) != normpath(source)) && continue
        for set in readdir(logdir), file in readdir(joinpath(logdir, set))
            m = match(r"^(.*)__(.*)\.txt$", file)
            m === nothing || !safe_name(dir) || !safe_name(set) || !safe_name(file) || (logs[(device, set, m[1], m[2])] = "data/$dir/logs/$set/$file")
        end
    end
    return logs
end

"""
    write_report(site, root; base = nothing, wall = 7200.0, title, link = nothing, reference = nothing, finished = false, assets = ".")

Write the report of the result directories under `root` to the directory `site`. `base` is a
`ResultSet` to compare with, `reference` the Ipopt reference and `link` a page to link at the
top, such as the pull request.
While `finished = false` the pages update themselves in place and the front page shows what
every worker is on. `assets` is where the stylesheet and script are, relative to `site`; with
the default they are written there.
"""
# The web server lists no directories, so `data/` gets a page per directory.
function write_listings(site, assets)
    data = joinpath(site, "data")
    isdir(data) || return
    for (dir, folders, files) in walkdir(data)
        where = relpath(dir, data)
        depth = where == "." ? 1 : 1 + length(splitpath(where))
        up = "../"^depth
        io = IOBuffer()
        println(io, "<h1>", where == "." ? "Raw data" : escape_html(where), "</h1><ul class=\"files\">")
        where == "." || println(io, "<li><a href=\"../\">..</a></li>")
        foreach(f -> println(io, "<li><a href=\"", escape_html(escape_url(f)), "/\">", escape_html(f), "/</a></li>"), sort(folders))
        for file in sort(files)
            file == "index.html" && continue
            println(io, "<li><a href=\"", escape_html(escape_url(file)), "\">", escape_html(file), "</a> <span class=\"m\">", Base.format_bytes(filesize(joinpath(dir, file))), "</span></li>")
        end
        println(io, "</ul>")
        rel = assets == "." ? rstrip(up, '/') : up * assets
        home = assets == "." ? up * "index.html" : rel * "/index.html"
        trail = "<span class=\"trail\"><a href=\"$(up)index.html\">Report</a></span><span class=\"trail\">Raw data</span>"
        page(joinpath(dir, "index.html"), "Raw data: MadNLP benchmarks", String(take!(io)), banner(home, trail); assets = rel)
    end
    return
end
escape_url(s) = replace(s, r"[^A-Za-z0-9_.~+-]" => c -> join(["%" * uppercase(string(b; base = 16, pad = 2)) for b in codeunits(c)]))

# The config of the Ipopt reference when it is a column beside a run of Ipopt itself.
const REFERENCE_IPOPT = "cmp:Ipopt reference:ipopt"

function write_report(site, root; base = nothing, wall = 7200.0, title = "MadNLP benchmark", link = nothing, reference = nothing, finished::Bool = false, assets = ".", live = !finished, only = nothing, own_label = "current", tiles = true)
    mkpath(site)
    chmod(site, 0o755)
    assets == "." && write_assets(site)
    logs = sync_data(site, root)
    write_listings(site, assets)
    repository = link === nothing ? nothing : match(r"^(https://github\.com/[^/]+/[^/]+)/", link)
    cand = from_directory(root, "this run")
    ipopt_only = !isempty(cand.rows) && all(k -> k[3] == "ipopt", keys(cand.rows))
    if reference !== nothing && repository !== nothing
        for (key, path) in reference.logs
            key = ipopt_only && key[4] == "ipopt" ? (key[1], key[2], key[3], REFERENCE_IPOPT) : key
            haskey(logs, key) && continue   # this run's own log of it comes first
            logs[key] = (isempty(ARCHIVE_URL[]) ? repository[1] : ARCHIVE_URL[]) * "/blob/$ARCHIVE_BRANCH/" * path
        end
    end
    write_instances(joinpath(site, "instances.json"), cand.rows, k -> (p = get(logs, k, ""); isempty(p) ? "" : joinpath(site, p)))
    # a run of Ipopt itself (config `ipopt`) is shown with its own results, not the reference's
    own_ipopt = any(k -> k[3] == "ipopt", keys(cand.rows))
    own_devices = sort!(unique!([k[1] for k in keys(cand.rows)]))
    own_keys = Set(keys(cand.rows))
    # until the run has results of its own there is nothing to compare: no reference, no base
    if isempty(cand.rows)
        reference, base = nothing, nothing
    end
    # a run of Ipopt alone is compared with the previous Ipopt run, the reference, not with MadNLP's
    # master (Sungho): the reference becomes a column of its own beside this run's Ipopt
    if ipopt_only
        base = nothing
        if reference !== nothing
            rekey(k) = (k[1], k[2], REFERENCE_IPOPT)
            for k in collect(keys(reference.rows))
                k[3] == "ipopt" && (reference.rows[rekey(k)] = pop!(reference.rows, k))
            end
            for d in (reference.revs, reference.harness), k in collect(keys(d))
                k[2] == "ipopt" && (d[(k[1], REFERENCE_IPOPT)] = pop!(d, k))
            end
        end
    end
    if only !== nothing
        # a subset: every column over its instances alone, so that sizes and progress are the subset's
        for rs in (reference, base)
            rs === nothing && continue
            for (k, rows) in rs.rows
                rs.rows[k] = Dict{String, Any}(c => r for (c, r) in rows if c in only)
            end
        end
    end
    if reference !== nothing
        mergewith!((mine, _) -> mine, cand.rows, reference.rows)
        mergewith!((mine, _) -> mine, cand.revs, reference.revs)
        mergewith!((mine, _) -> mine, cand.harness, reference.harness)
        mergewith!((mine, _) -> mine, cand.options, reference.options)
    end
    sides = report_sides(cand, base; own = own_label)
    set_titles!(sides, cand, base, repository === nothing ? nothing : repository[1])
    walls = device_walls(root, wall)
    sets = sort!(unique!([k[2] for k in keys(cand.rows)]))
    stamp = Dates.format(now(UTC), "yyyy-mm-dd HH:MM:SS")
    # the bar pinned to the top of every page
    devices = unique!(vcat([s.key[1] for s in sides if s.key[2] != "ipopt"], own_ipopt ? ["cpu"] : String[]))
    # the pages of the report as tabs, the summary first (Sungho), then each set, then the workers
    tabs = ["<a href=\"index.html\">Summary</a>"; ["<a href=\"$(page_name("", set))\">$(get(SET_TITLES, set, set))</a>" for set in sets]]
    finished || push!(tabs, "<a href=\"workers.html\">Workers</a>")
    menu = "<nav class=\"tabs\">" * join(tabs) * "<a class=\"raw\" href=\"data/\">Raw data</a></nav>"
    # the trail names the job only, `MadSuite benchmarks / MadNLP / Job 130`; its short title is the
    # line under it (Sungho)
    job = match(r"^(Job \d+): (.*)$", title)
    crumb, subtitle = job === nothing ? (title, "") : (job[1], job[2])
    # only a commit hash or a pull request number links to GitHub (Sungho), never the job's name
    gh = link === nothing ? nothing : match(r"/(pull|commit)/([0-9a-f]+|\d+)", link)
    ref = gh === nothing ? "" : " <a class=\"m\" href=\"" * escape_html(link) * "\">" * (gh[1] == "pull" ? "#" * gh[2] : first(gh[2], 8)) * "</a>"
    trail = "<span class=\"trail\">" * escape_html(crumb) * "</span>"
    line = origin_badge(subtitle) * (isempty(subtitle) ? "" : "<span class=\"subtitle\">" * escape_html(subtitle) * "</span>") * ref * " " *
        state_badge(finished ? "finished" : "running") * " <span class=\"m\">updated <span class=\"ago\" data-t=\"$(replace(stamp, " " => "T"))Z\">$stamp UTC</span></span>"
    bar = banner(assets == "." ? "index.html" : "$assets/index.html", trail, line, menu)
    for set in sets
        set_page(site, set, "", sides, cand, base, walls, logs, bar; refresh = live, assets)
        # the pages of a set per device, from before: to the one page of the set
        for device in DEVICES
            write(joinpath(site, "$device-$set.html"), "<!doctype html><meta charset=\"utf-8\"><meta name=\"robots\" content=\"noindex, nofollow\"><meta http-equiv=\"refresh\" content=\"0; url=$set.html\"><a href=\"$set.html\">$set</a>\n")
        end
    end
    finished || workers_page(site, root, bar, assets)
    io = IOBuffer()
    println(io, "<h1>Summary</h1>")
    errors = not_run(cand, own_keys)
    print(io, not_run_note(errors))
    # a run's progress; a report compares, so it has none (Sungho)
    counts = progress(io, devices, sets, sides, cand, base, walls; bar_only = !tiles)
    summary_table(io, [(set, "") for set in sets], sides, cand, base, walls)
    println(io, "<h2>Solvers</h2>")
    solver_table(io, sides, cand, base, repository === nothing ? nothing : repository[1])
    for device in devices
        machines = get(cand.machines, device, String[])
        isempty(machines) || println(io, "<p class=\"m\">", uppercase(device), ": ", escape_html(join(machines, "; ")), "</p>")
    end
    versions = filter(!=("–"), unique!(collect(values(cand.harness))))
    ipopt_versions = unique!([v for (k, v) in cand.harness if k[2] == "ipopt"])
    own_versions = unique!([v for (k, v) in cand.harness if k[2] != "ipopt"])
    if !isempty(ipopt_versions) && !isempty(own_versions) && ipopt_versions != own_versions
        println(io, "<p class=\"m fail\">The Ipopt reference is from benchmark ", escape_html(join(ipopt_versions, ", ")),
                ", as benchmark ", escape_html(join(own_versions, ", ")), " has none yet: compare with care.</p>")
    end
    println(io, "<p class=\"m\">Benchmark ", escape_html(join(versions, ", ")), ": the version fixes the instances, the options, Ipopt and HSL.</p>")
    # the runs the base names link to their reports
    base === nothing || isempty(base.label) || println(io, "<p class=\"m\">Base: ", replace(escape_html(base.label), r"\b(run-[a-z0-9-]+|pr-\d+(?:-[0-9a-f]{8})?|master-[0-9a-f]{8})\b" => m -> "<a href=\"../$m/\">$m</a>"), "</p>")
    # a run that asked for another limit is held to it (`side_wall`): say which
    asked = [(s.label, side_wall(s, cand, base, walls)) for s in sides if side_wall(s, cand, base, walls) != walls[side_device(s)]]
    limits = "CPU " * string(round(Int, walls["cpu"])) * " s, GPU " * string(round(Int, walls["cuda"])) * " s" *
        (isempty(asked) ? ", for every solver on those pages" : "; " * join(["$(escape_html(l)) $(round(Int, w)) s" for (l, w) in asked], ", ") * ", as their runs asked")
    println(io, "<p class=\"m\">SGM: shifted geometric mean of the solve time, with a shift of 10 s and a failure counting as the time limit of a solve (", limits, "), over the problems that all solvers shown have run. SSGM: the SGM scaled so that Ipopt, or the best solver where Ipopt has not run, is 1.</p>")
    page(joinpath(site, "index.html"), title, String(take!(io)), bar; refresh = live, assets)
    # for a check outside this machine that the report is alive
    write_atomic(joinpath(site, "status.json"), "{\"state\":\"$(finished ? "finished" : "running")\",\"updated\":\"$stamp\"}\n")
    # how much of the run is done, over every device: instances with a result, of all
    return (; done = sum(first, counts; init = 0), total = sum(last, counts; init = 0), devices = own_devices)
end

# The theme of every page: Bootstrap, this site's stylesheet and its script, all served locally.
const ASSETS = joinpath(dirname(@__DIR__), "assets")
function write_assets(site)
    for name in readdir(ASSETS)
        write_atomic(joinpath(site, name), read(joinpath(ASSETS, name)))
    end
    return
end

"""
    write_index(site, runs; repository)

Write the list of benchmarks to `site/index.html`: the running pull requests, the finished ones
and the archived results. `runs` holds `(; name, pr, title, commit, state, updated)` per run; `pr` is empty for a manual run.
"""
# " at <sha8>" for the folder of one commit of a pull request
at_commit(name) = (m = match(r"^pr-\d+-([0-9a-f]{8})$", name); m === nothing ? "" : " at " * m[1])

function write_index(site, runs; repository, reports = [])
    write_assets(site)
    code = "https://github.com/" * repository
    io = IOBuffer()
    # reports first: compositions of runs, made through the API (Sungho)
    if !isempty(reports)
        println(io, "<h2>Reports</h2><div class=\"wide\"><table id=\"reports\" class=\"table table-sm\"><thead><tr><th>report</th><th class=\"l\">columns</th><th class=\"l\">state</th><th>updated</th></tr></thead><tbody>")
        for r in sort(reports; by = r -> parse(Int, r.name[8:end]), rev = true)
            cols = join(escape_html.(r.labels), ", ")
            println(io, "<tr><td><a class=\"trunc\" href=\"$(escape_html(r.name))/\" title=\"$(escape_html(r.title))\">Report $(r.name[8:end]): $(escape_html(r.title))</a></td><td class=\"l\"><span class=\"trunc\" title=\"$cols\">$cols</span></td><td class=\"l\">$(state_badge(r.state))</td><td>$(local_time(r.updated))</td></tr>")
        end
        println(io, "</tbody></table></div>")
    end
    # One list of every run, however it was started (Sungho): pull requests, master, runs on the
    # queue's machines or on clusters, the archived results and the Ipopt references. Running first,
    # then the newest.
    row(name_html, device, github, commit, state, updated, files, by = "") = "<tr><td>$name_html</td><td class=\"l\">$device</td><td class=\"l\">$github</td><td class=\"l\">$commit</td><td class=\"l\">$by</td><td class=\"l\">$state</td><td>$updated</td><td class=\"l\">$files</td></tr>"
    devices_of(r) = join(device_tag.(get(r, :devices, String[])), " ")
    commit_link(c) = occursin(r"^[0-9a-f]{40}$", c) ? "<a href=\"$code/commit/$c\">$(first(c, 8))</a>" : escape_html(first(c, 8))
    # a long name (a job's title, its nodes) is cut to the column's width; the whole of it on hover
    short(text, href) = "<a class=\"trunc\" href=\"$href\" title=\"$(escape_html(text))\">$(escape_html(text))</a>"
    live_row(r) = row(
        isempty(r.pr) ? origin_badge(replace(r.title, r"^Job \d+: " => "")) * short(replace(r.title, r"^Manual run: " => ""), escape_html(r.name) * "/") :
            "<a href=\"$(escape_html(r.name))/\">#" * escape_html(r.pr) * at_commit(r.name) * "</a>",
        devices_of(r),
        isempty(r.pr) ? "–" : "<a href=\"$code/pull/$(escape_html(r.pr))\">#$(escape_html(r.pr))</a>",
        commit_link(r.commit),
        state_badge(shown_state(r)) * (shown_state(r) == "running" && get(r, :total, 0) > 0 ? " <span class=\"m\">$(r.done)/$(r.total)</span>" : ""),
        local_time(r.updated),
        "<a href=\"$(escape_html(r.name))/data/\">files</a>",
        # who started it (Sungho): the GitHub user
        escape_html(String(get(r, :by, ""))),
    )
    running = [r for r in runs if shown_state(r) == "running"]
    finished = [r for r in runs if shown_state(r) != "running"]
    # a fixed order, so that the list does not reorder itself while runs report (Sungho): the newest
    # job first, by its number; others by when they last changed
    job_number(r) = (m = match(r"^run-x(\d+)-", r.name); m === nothing ? 0 : parse(Int, m[1]))
    order(rs) = sort(rs; by = r -> (job_number(r), r.updated), rev = true)
    # the running ones are the app's current jobs, above this list (Sungho: reports, current jobs, past jobs)
    rows = [live_row(r) for r in order(finished)]
    paths = split(archive_git("ls-tree", "-r", "--name-only", "origin/$ARCHIVE_BRANCH"), '\n'; keepempty = false)
    archived = [match(r"^([^/]+)/([0-9a-f]{40})/summary\.md$", p) for p in paths]
    filter!(!isnothing, archived)
    commits = unique!([String(m[2]) for m in archived])
    for commit in commits
        machines = [replace(m[1], "_" => " ") for m in archived if m[2] == commit]
        push!(rows, row(short("master $(first(commit, 8)): $(join(machines, ", "))", "archive/$commit/"), "",
            "–", commit_link(commit), state_badge("archived"), "", "<a href=\"archive/$commit/data/\">files</a>"))
    end
    versions = unique!([m[1] for m in filter(!isnothing, [match(r"^ipopt/([^/]+)/", p) for p in paths])])
    tree = isempty(ARCHIVE_URL[]) ? code : escape_html(ARCHIVE_URL[])
    for v in versions
        push!(rows, row("<a href=\"$tree/tree/$ARCHIVE_BRANCH/ipopt/$(escape_html(v))\">Ipopt reference, benchmark $(escape_html(v))</a>", device_tag("cpu"), "–", "–", state_badge("reference"), "", "<a href=\"$tree/tree/$ARCHIVE_BRANCH/ipopt/$(escape_html(v))\">files</a>"))
    end
    println(io, "<h2>Past jobs</h2><input id=\"runsearch\" class=\"form-control form-control-sm mb-2\" placeholder=\"Search runs: name, commit, device, user, state\" aria-label=\"Search runs\"><div class=\"wide\"><table id=\"runs\" class=\"table table-sm\"><thead><tr><th>run</th><th class=\"l\">device</th><th class=\"l\">PR</th><th class=\"l\">commit</th><th class=\"l\">by</th><th class=\"l\">state</th><th>updated</th><th class=\"l\">raw data</th></tr></thead><tbody>")
    foreach(r -> println(io, r), rows)
    println(io, "</tbody></table></div><nav id=\"runpages\" class=\"pages\" aria-label=\"Pages of runs\"></nav>")
    line = "<span class=\"m\">$(length(running)) running, $(length(finished)) finished, $(length(commits)) archived</span>"
    page(joinpath(site, "index.html"), "MadNLP benchmarks", String(take!(io)), banner("index.html", "", line); refresh = true)
    return
end
