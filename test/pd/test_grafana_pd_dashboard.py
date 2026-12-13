import json
import re
from itertools import combinations
from pathlib import Path

import pytest
import yaml

METRICS = Path(__file__).resolve().parents[2] / "examples/metrics"
DASHBOARD = METRICS / "grafana_pd.json"
SELECTOR = re.compile(r"([a-zA-Z_:][a-zA-Z0-9_:]*)\{([^{}]*)\}")


@pytest.fixture(scope="module")
def dashboard():
    return json.loads(DASHBOARD.read_text())


@pytest.fixture(scope="module")
def top_level_panels(dashboard):
    return dashboard["panels"]


@pytest.fixture(scope="module")
def metric_panels(top_level_panels):
    return {
        p["id"]: p
        for row in top_level_panels
        for p in (row, *row.get("panels", []))
        if p.get("targets")
    }


def panel_url(panel_id, variables):
    return (
        f"d/${{__dashboard.uid}}/pd?viewPanel={panel_id}"
        "&from=${__from}&to=${__to}"
        + "".join(f"&${{{v['name']}:queryparam}}" for v in variables)
    )


def test_every_metric_links_to_its_own_explanation_and_back(
    dashboard, top_level_panels
):
    variables = dashboard["templating"]["list"]
    panels = [
        panel for item in top_level_panels for panel in (item, *item.get("panels", []))
    ]
    by_id = {panel["id"]: panel for panel in panels}
    assert len(by_id) == len(panels)
    notes = {p["id"]: p for p in by_id[90]["panels"]}
    assert len(notes) == 61
    metrics = [panel for panel in panels if panel.get("targets")]
    assert {p["id"] + 100 for p in metrics} == notes.keys()

    for metric in metrics:
        note = notes[metric["id"] + 100]
        (link,) = metric["links"]
        assert link in metric["fieldConfig"]["defaults"]["links"]
        assert link["url"] == panel_url(note["id"], variables)
        assert note["type"] == "text"
        assert note["options"]["mode"] == "markdown"
        assert link["title"] == note["title"]
        assert note["links"][0]["url"] == panel_url(metric["id"], variables)
        pos = note["gridPos"]
        assert (pos["w"], pos["h"]) == (12, 9) and pos["x"] in (0, 12)

        content = note["options"]["content"]
        assert metric["title"] in content
        assert "**采集端**" in content and "### 统计口径" in content
        for target in metric["targets"]:
            selectors = SELECTOR.findall(target["expr"])
            assert selectors, target["expr"]
            for selector, _ in selectors:
                assert f"`{selector}`" in content, (metric["title"], selector)


def histogram_samples(name, role):
    return {f"ucm:{name}_{suffix}": role for suffix in ("bucket", "sum", "count")}


def test_profiler_panels_query_the_expected_series_and_roles(top_level_panels):
    expected = {
        38: histogram_samples("pd_kv_load_seconds", "d"),
        39: histogram_samples("pd_prefill_save_wait_seconds", "p"),
        40: {"ucm:pd_loading_requests": "d"},
        41: {"ucm:pending_load_tasks": "d", "ucm:pending_dump_tasks": "p"},
        42: {
            "ucm:scheduler_save_bytes_total": "p",
            "ucm:scheduler_load_bytes_total": "d",
        },
        43: {
            f"ucm:prefix_query_{outcome}_requests_total": "d"
            for outcome in ("full_hit", "partial_hit", "miss")
        },
        44: histogram_samples("load_duration", "d"),
        45: {"ucm:load_requests_num_total": "d", "ucm:load_blocks_num_total": "d"},
    }
    panels = {p["id"]: p for row in top_level_panels for p in row.get("panels", [])}
    for panel_id, series in expected.items():
        found = set()
        for target in panels[panel_id]["targets"]:
            selectors = SELECTOR.findall(target["expr"])
            assert selectors, (panel_id, target)
            for name, matchers in selectors:
                found.add(name)
                labels = {matcher.strip() for matcher in matchers.split(",")}
                assert f'instance=~"${series[name]}_instance"' in labels
                if panel_id in (38, 39, 40, 42, 43):
                    assert 'worker_rank="scheduler"' in labels, (panel_id, name)
                else:
                    assert 'worker_rank="scheduler"' not in labels, (panel_id, name)
        assert found == series.keys(), panel_id


def test_profiler_panels_are_grouped_and_scaled(top_level_panels):
    rows = {p["id"]: p for p in top_level_panels if p["type"] == "row"}
    row_ids = list(rows)
    assert row_ids[row_ids.index(31) : row_ids.index(7) + 1] == [31, 37, 7]
    assert rows[37]["collapsed"] is True
    for row_id, ids in ((1, [38, 39]), (31, [40, 41, 70, 71]), (37, [42, 43, 44, 45])):
        added = rows[row_id]["panels"][-len(ids) :]
        assert [p["id"] for p in added] == ids
        for left, right in zip(added[::2], added[1::2]):
            a, b = left["gridPos"], right["gridPos"]
            assert left["type"] == right["type"] == "timeseries"
            assert (a["x"], b["x"], a["w"], b["w"]) == (0, 12, 12, 12)
            assert a["y"] == b["y"]

    by_id = {p["id"]: p for row in rows.values() for p in row["panels"]}
    for panel_id, unit in (
        (38, "s"),
        (39, "s"),
        (40, "short"),
        (41, "short"),
        (42, "short"),
        (43, "percentunit"),
        (44, "ms"),
    ):
        assert by_id[panel_id]["fieldConfig"]["defaults"]["unit"] == unit
    share_scale = by_id[43]["fieldConfig"]["defaults"]
    assert (share_scale["min"], share_scale["max"]) == (0, 1)
    load_rate = by_id[45]
    assert load_rate["fieldConfig"]["defaults"]["unit"] == "reqps"
    (ratio,) = (
        t for t in load_rate["targets"] if "ucm:load_blocks_num_total{" in t["expr"]
    )
    (right_axis,) = (
        override
        for override in load_rate["fieldConfig"]["overrides"]
        if {"id": "custom.axisPlacement", "value": "right"} in override["properties"]
    )
    assert right_axis["matcher"] == {"id": "byFrameRefID", "options": ratio["refId"]}


def test_grid_positions_do_not_overlap_within_the_same_row(top_level_panels):
    # A collapsed row's children occupy their own grid until the row is opened.
    groups = [row["panels"] for row in top_level_panels if row.get("panels")]
    for siblings in [top_level_panels, *groups]:
        for left, right in combinations(siblings, 2):
            a, b = left["gridPos"], right["gridPos"]
            assert (
                a["x"] + a["w"] <= b["x"]
                or b["x"] + b["w"] <= a["x"]
                or a["y"] + a["h"] <= b["y"]
                or b["y"] + b["h"] <= a["y"]
            ), (left["id"], right["id"], a, b)


def test_joint_diagnostics_and_engine_panels_are_grouped(top_level_panels):
    rows = {p["id"]: p for p in top_level_panels if p["type"] == "row"}
    assert list(rows) == [13, 46, 26, 1, 31, 37, 7, 18, 90]
    assert rows[46]["title"] == "P/D 联合诊断 · 瓶颈归因与干扰分析"
    assert rows[26]["title"] == "vLLM 引擎 · P/D 吞吐、ITL、水位与调度等待"
    for y, row_id in enumerate((46, 26, 1, 31, 37, 7, 18, 90), start=28):
        assert rows[row_id]["collapsed"] is True
        assert rows[row_id]["gridPos"] == {"x": 0, "y": y, "w": 24, "h": 1}

    assert [p["id"] for p in rows[26]["panels"][:4]] == [27, 28, 29, 30]
    assert [p["id"] for p in rows[90]["panels"][31:41]] == list(range(147, 157))
    new_groups = (
        (rows[46]["panels"][:6], range(47, 53), 29, 8),
        (rows[26]["panels"][4:8], range(53, 57), 45, 8),
    )
    for panels, ids, first_y, height in new_groups:
        assert [p["id"] for p in panels] == list(ids)
        for index, panel in enumerate(panels):
            assert panel["gridPos"] == {
                "x": 12 * (index % 2),
                "y": first_y + height * (index // 2),
                "w": 12,
                "h": height,
            }


def test_joint_and_engine_queries_use_the_expected_series(top_level_panels):
    def mean(name, role):
        return {f"{name}_sum": role, f"{name}_count": role}

    def quantile(name, role):
        return {f"{name}_bucket": role, f"{name}_count": role}

    http = "pd_proxy_prefill_http_seconds"
    forward = "pd_proxy_p_response_to_d_send_seconds"
    first_token = "pd_proxy_d_send_to_first_token_seconds"
    load = "ucm:pd_kv_load_seconds"
    itl = quantile("vllm:inter_token_latency_seconds", "d")
    cache = {"vllm:kv_cache_usage_perc": "p|d"}
    running = {"vllm:num_requests_running": "p|d"}
    read = {"ucm:store_load_completed_bytes_total": "d"}
    logical_read = {"ucm:scheduler_load_bytes_total": "d"}
    expected_targets = {
        47: [
            mean(http, "proxy"),
            mean(forward, "proxy"),
            mean(first_token, "proxy"),
            mean("ucm:pd_visibility_wait_seconds", "d")
            | mean(load, "d")
            | mean(first_token, "proxy"),
        ],
        48: [itl, read, {"mooncake_te_read_bytes_total": "te"}],
        49: [
            quantile(http, "proxy"),
            quantile("ucm:pd_prefill_save_wait_seconds", "p"),
            {"ucm:pending_dump_tasks": "p"},
        ],
        50: [
            quantile(load, "d"),
            quantile("ucm:pd_worker_ready_spread_seconds", "d"),
            {"ucm:pd_loading_requests": "d"},
            {"ucm:pending_load_tasks": "d"},
        ],
        51: [
            read | logical_read,
            {
                "ucm:store_dump_completed_bytes_total": "p",
                "ucm:scheduler_save_bytes_total": "p",
            },
            logical_read | {f"{load}_sum": "d"},
        ],
        52: [
            cache,
            running,
            {"vllm:num_requests_waiting": "p|d"},
            {"ucm:pd_visibility_waiting_requests": "d"},
        ],
        53: [itl, itl, itl],
        54: [{"vllm:prompt_tokens_total": "p"}, {"vllm:generation_tokens_total": "d"}],
        55: [cache, {"vllm:num_preemptions_total": "p|d"}],
        56: [running],
    }
    scheduler_metrics = {
        load,
        "ucm:pd_prefill_save_wait_seconds",
        "ucm:pd_loading_requests",
        "ucm:pd_visibility_waiting_requests",
        "ucm:scheduler_load_bytes_total",
        "ucm:scheduler_save_bytes_total",
    }
    panels = {p["id"]: p for row in top_level_panels for p in row.get("panels", [])}
    for panel_id, series_by_target in expected_targets.items():
        targets = {t["refId"]: t for t in panels[panel_id]["targets"]}
        assert len(targets) == len(series_by_target)
        for ref_id, series in zip("ABCD", series_by_target):
            expr = targets[ref_id]["expr"]
            selectors = SELECTOR.findall(expr)
            assert {name for name, _ in selectors} == series.keys(), (panel_id, ref_id)
            for name, matchers in selectors:
                labels = {m.strip() for m in matchers.split(",")}
                role = series[name]
                if role == "p|d":
                    assert (
                        'instance=~"$p_instance"' in expr
                        and 'instance=~"$d_instance"' in expr
                    )
                    assert "by (instance)" in expr
                else:
                    assert f'instance=~"${role}_instance"' in labels
                metric = re.sub(r"_(sum|count|bucket)$", "", name)
                if metric in scheduler_metrics:
                    assert 'worker_rank="scheduler"' in labels, (panel_id, ref_id, name)
                if panel_id == 47 and role == "proxy":
                    assert 'outcome="success"' in labels, (panel_id, ref_id)
            if any(name.endswith("_bucket") for name in series):
                quantile = (
                    {"A": 0.5, "B": 0.95, "C": 0.99}[ref_id] if panel_id == 53 else 0.95
                )
                assert f"histogram_quantile({quantile}," in expr
                group = "backend" if panel_id == 49 and ref_id == "A" else ""
                guard = expr.split(f"and on ({group})")
                assert len(guard) == 2 and "_count{" in guard[1] and "> 0" in guard[1]
                if series == itl:
                    assert re.search(r"\*\s*1000\b", expr)
            # Only data-dependent denominators require a positive-value filter.
            divisions = len(re.findall(r"/(?!\s*1048576\b)", expr))
            assert len(re.findall(r">\s*0\b", expr)) >= divisions, (panel_id, ref_id)


def test_joint_and_engine_panel_axes(top_level_panels):
    expected_axes = {
        47: ("s", {"D": "percentunit"}),
        48: ("ms", {"B": "short", "C": "short"}),
        49: ("s", {"C": "short"}),
        50: ("s", {"C": "short", "D": "short"}),
        51: ("short", {"C": "short"}),
        52: ("percentunit", {"B": "short", "C": "short", "D": "short"}),
        53: ("ms", {}),
        54: ("short", {}),
        55: ("percentunit", {"B": "ops"}),
        56: ("short", {}),
    }
    panels = {p["id"]: p for row in top_level_panels for p in row.get("panels", [])}
    for panel_id, (unit, right_units) in expected_axes.items():
        panel = panels[panel_id]
        assert panel["type"] == "timeseries"
        defaults = panel["fieldConfig"]["defaults"]
        assert defaults["unit"] == unit
        assert defaults.get("custom", {}).get("stacking", {}).get("mode") != "normal"
        refs = {t["refId"] for t in panel["targets"]}
        fields = {ref: dict(defaults) for ref in refs}
        for override in panel["fieldConfig"]["overrides"]:
            matcher = override["matcher"]
            props = {p["id"]: p["value"] for p in override["properties"]}
            if props.get("custom.axisPlacement") == "right":
                assert matcher["id"] == "byFrameRefID"
            if matcher["id"] == "byFrameRefID":
                assert matcher["options"] in refs
                fields[matcher["options"]].update(props)
        assert {
            ref: field["unit"]
            for ref, field in fields.items()
            if field.get("custom.axisPlacement") == "right"
        } == right_units
        if unit == "percentunit":
            assert (fields["A"]["min"], fields["A"]["max"]) == (0, 1)
            assert all(fields[ref].get("max") is None for ref in right_units)
        if panel_id in (48, 51):
            assert all(
                "MiB/s" in fields[ref]["custom.axisLabel"] for ref in right_units
            )


def test_engine_stages_lengths_and_per_replica_gauges(top_level_panels):
    engine_row = next(p for p in top_level_panels if p["id"] == 26)
    panels = {p["id"]: p for p in engine_row["panels"]}
    assert list(panels)[-5:] == [57, 58, 59, 60, 63]
    (stages,) = panels[57]["targets"]
    stage_expr = stages["expr"]
    name, matchers = SELECTOR.findall(stage_expr)[0]
    assert (
        name == "vllm:num_requests_kv_fetch_by_stage"
        and 'instance=~"$d_instance"' in matchers
    )
    assert {"waiting_to_start", "in_progress", "completed_waiting"} == set(
        re.search(r'stage=~"([^"]+)"', matchers).group(1).split("|")
    )
    assert "{{stage}}" in stages["legendFormat"]
    assert "or vector" not in stage_expr.lower()

    length_targets = set()
    for target in panels[58]["targets"]:
        expr = target["expr"]
        bound = re.search(r"histogram_quantile\(([\d.]+),", expr).group(1)
        bucket, count = SELECTOR.findall(expr)
        family = bucket[0].removesuffix("_bucket")
        role = "p" if family == "vllm:request_prompt_tokens" else "d"
        assert (
            count == (family + "_count", bucket[1])
            and f'instance=~"${role}_instance"' in bucket[1]
        )
        assert "and on ()" in expr and "> 0" in expr
        length_targets.add((bound, family))
    assert length_targets == {
        (bound, name)
        for bound in ("0.5", "0.95")
        for name in ("vllm:request_prompt_tokens", "vllm:request_generation_tokens")
    }

    for panel_id, name in (
        (59, "vllm:num_requests_waiting"),
        (60, "vllm:kv_cache_usage_perc"),
    ):
        (target,) = panels[panel_id]["targets"]
        # Preserve the engine labels when combining both instances.
        assert set(target["expr"].split(" or ")) == {
            f'{name}{{job="$job",instance=~"${side}_instance"}}' for side in ("p", "d")
        }
        for label in ("instance", "engine"):
            assert "{{" + label + "}}" in target["legendFormat"]


def test_sample_counts_match_their_p95_population(top_level_panels):
    by_id = {
        p["id"]: p for row in top_level_panels for p in (row, *row.get("panels", []))
    }
    assert [p["id"] for p in by_id[46]["panels"][-2:]] == [61, 62]

    # Each count must select the same labels and window as the source percentile.
    sources = {
        61: [(14, "A"), (15, "A"), (17, "A"), (48, "A"), (16, "A")],
        62: [(3, "A"), (50, "A"), (50, "B"), (49, "B")],
    }
    for panel_id, references in sources.items():
        targets = by_id[panel_id]["targets"]
        assert len(targets) == len(references)
        for target, (source_id, ref) in zip(targets, references):
            source = next(
                t["expr"] for t in by_id[source_id]["targets"] if t["refId"] == ref
            )
            assert "histogram_quantile(0.95," in source
            bucket, labels = next(
                pair for pair in SELECTOR.findall(source) if pair[0].endswith("_bucket")
            )
            expr = target["expr"]
            ((name, filters),) = SELECTOR.findall(expr)
            assert name == bucket.removesuffix("_bucket") + "_count"
            assert set(filters.split(",")) == set(labels.split(","))
            if name.startswith("pd_proxy_"):
                assert "sum by (backend) (increase(" in expr
            else:
                assert "sum(increase(" in expr
            assert "[$__rate_interval]" in expr and "[$__rate_interval]" in source
            assert " or " not in expr and "> 0" not in expr


def test_request_length_distribution_uses_each_roles_own_sample_count(
    top_level_panels,
):
    panel = next(
        p for row in top_level_panels for p in row.get("panels", []) if p["id"] == 63
    )
    assert panel["type"] == "table"
    (target,) = panel["targets"]
    assert target["instant"] and target["format"] == "table"
    branches = re.split(r"\s+or\s+", target["expr"])
    assert len(branches) == 2
    for expr, (role, family) in zip(
        branches,
        (("p", "vllm:request_prompt_tokens"), ("d", "vllm:request_generation_tokens")),
    ):
        (bucket, selected), (count, total) = SELECTOR.findall(expr)
        assert bucket == family + "_bucket" and count == family + "_count"
        labels = {'job="$job"', f'instance=~"${role}_instance"'}
        assert set(total.split(",")) == labels
        assert set(selected.split(",")) == labels | {'le!="+Inf"'}
        assert expr.count("[$__range]") == 2 and expr.count("increase(") == 2
        assert "sum by (instance, le)" in expr
        assert "on (instance) group_left" in expr and "> 0" in expr


def test_shared_job_uses_only_native_target_labels(dashboard):
    assert dashboard["uid"] == "ucm-pd-handoff"
    assert not re.search(r"pd_backend|pd_role|\$backend", json.dumps(dashboard))
    variables = {v["name"]: v for v in dashboard["templating"]["list"]}
    assert variables.keys() == {
        "DS_PROMETHEUS",
        "job",
        "p_instance",
        "d_instance",
        "proxy_instance",
        "te_instance",
    }
    job = variables["job"]
    assert job["query"]["query"] == "label_values(up, job)"
    assert not job["multi"] and not job["includeAll"]

    # P and D share a target list. An unfiltered All would mix the two roles.
    for name in ("p_instance", "d_instance"):
        var = variables[name]
        assert var["multi"] and not var["includeAll"]
        assert var["definition"] == var["query"]["query"]
        assert 'up{job="$job"' in var["definition"]
    assert 'instance!~"$p_instance"' in variables["d_instance"]["definition"]

    for name in ("proxy_instance", "te_instance"):
        var = variables[name]
        assert var["multi"] and var["includeAll"]
        assert var["current"]["value"] == ["$__all"]
        assert var["definition"] == var["query"]["query"]
        assert 'job="$job"' in var["definition"]
    assert (
        'pd_proxy_requests_total{job="$job",backend=~"ucm|mooncake"}'
        in variables["proxy_instance"]["definition"]
    )
    assert (
        "mooncake_te_(read|write)_requests_total"
        in variables["te_instance"]["definition"]
    )

    config = yaml.safe_load((METRICS / "prometheus_pd.yaml").read_text())
    (job,) = config["scrape_configs"]
    assert job["job_name"] == variables["job"]["current"]["value"]
    (group,) = job["static_configs"]
    assert "labels" not in group
    prefill = set(variables["p_instance"]["current"]["value"])
    decode = set(variables["d_instance"]["current"]["value"])
    assert prefill and decode and prefill.isdisjoint(decode)
    assert prefill | decode < set(group["targets"])


def test_shared_job_scopes_every_query_to_the_selected_deployment(metric_panels):
    instances = {'instance=~"$p_instance"', 'instance=~"$d_instance"'}
    for panel in metric_panels.values():
        for target in panel["targets"]:
            for name, matchers in SELECTOR.findall(target["expr"]):
                labels = set(matchers.split(","))
                assert 'job="$job"' in labels
                if name.startswith("pd_proxy_"):
                    assert 'instance=~"$proxy_instance"' in labels
                    if panel["id"] == 47 and target["refId"] == "D":
                        # Only UCM timings can be divided by the UCM proxy mean.
                        assert 'backend="ucm"' in labels
                    else:
                        assert 'backend=~"ucm|mooncake"' in labels
                        if panel["id"] != 66:
                            assert "{{backend}}" in target["legendFormat"]
                            assert re.search(r"by \([^)]*\bbackend\b", target["expr"])
                elif name.startswith("mooncake_te_") or panel["id"] == 23:
                    assert labels == {'job="$job"', 'instance=~"$te_instance"'}
                else:
                    assert len(labels & instances) == 1

    # A successful engine scrape alone says nothing about proxy coverage.
    proxy = metric_panels[66]["targets"][0]["expr"]
    assert "pd_proxy_requests_total{" in proxy and "by (instance)" in proxy
    for panel_id in (27, 28, 29, 30, 52, 55, 56, 63):
        for target in metric_panels[panel_id]["targets"]:
            if panel_id == 52 and target["refId"] == "D":
                continue  # Shared KV visibility is a D-side total.
            expr = target["expr"]
            if panel_id not in (27, 28, 63):
                assert all(matcher in expr for matcher in instances)
            assert re.search(r"by \([^)]*\binstance\b", expr)


def test_shared_job_handoff_summary_distinguishes_totals_and_window_samples(
    metric_panels,
):
    count = 'ucm:pd_kv_handoff_seconds_count{job="$job",instance=~"$d_instance"}'
    bucket = count.replace("_count{", "_bucket{")
    for panel_id in (5, 67, 68):
        assert metric_panels[panel_id]["targets"][0]["instant"]
    assert metric_panels[67]["targets"][0]["expr"] == f"sum({count})"
    increase = f"sum(increase({count}[$__range]))"
    assert metric_panels[5]["targets"][0]["expr"] == increase
    p95 = metric_panels[68]["targets"][0]["expr"]
    assert (
        f"histogram_quantile(0.95, sum by (le) (increase({bucket}[$__range])))" in p95
    )
    assert f"and on () ({increase} > 0)" in p95


def test_te_panels_report_native_task_metrics_and_bandwidth(metric_panels):
    for direction in ("read", "write"):
        prefix = f"mooncake_te_{direction}_"
        for panel_id, suffixes in {
            69: ("bytes_total",),
            21: ("requests_total", "latency_us_count"),
            22: ("failures_total", "timeouts_total"),
        }.items():
            expressions = [
                t["expr"]
                for t in metric_panels[panel_id]["targets"]
                if prefix in t["expr"]
            ]
            assert len(expressions) == len(suffixes)
            for suffix in suffixes:
                assert any(f"sum(rate({prefix}{suffix}{{" in e for e in expressions)
            assert all("[$__rate_interval]" in e for e in expressions)

    bandwidth = metric_panels[69]
    assert "MiB/s" in bandwidth["fieldConfig"]["defaults"]["unit"]
    for target in bandwidth["targets"]:
        assert "/ 1048576" in target["expr"]
    read = next(
        t["expr"]
        for t in bandwidth["targets"]
        if "mooncake_te_read_bytes_total" in t["expr"]
    )
    for panel_id in (11, 48):
        assert read in {t["expr"] for t in metric_panels[panel_id]["targets"]}


def test_te_histograms_merge_workers_and_skip_empty_windows(metric_panels):
    for panel_id, metric, unit, bounds in (
        (19, "latency_us", "ms", {"0.5", "0.95", "0.99"}),
        (20, "size_bytes", "bytes", {"0.5", "0.95"}),
    ):
        panel = metric_panels[panel_id]
        assert panel["fieldConfig"]["defaults"]["unit"] == unit
        for side in ("read", "write"):
            family = f"mooncake_te_{side}_{metric}"
            expressions = [t["expr"] for t in panel["targets"] if family in t["expr"]]
            assert len(expressions) == len(bounds) + 1
            observed = set()
            for expr in expressions:
                assert f"sum(rate({family}_count{{" in expr and "> 0" in expr
                assert ("/ 1000" in expr) == (unit == "ms")
                if "histogram_quantile" in expr:
                    assert f"sum by (le) (rate({family}_bucket{{" in expr
                    observed.add(re.search(r"histogram_quantile\(([\d.]+),", expr)[1])
                else:
                    assert f"sum(rate({family}_sum{{" in expr
            assert observed == bounds


def test_te_coverage_excludes_non_te_targets_in_the_same_job(metric_panels):
    targets = {t["refId"]: t["expr"] for t in metric_panels[23]["targets"]}
    assert "[$__range]" in targets["A"]
    for direction in ("read", "write"):
        assert f"mooncake_te_{direction}_requests_total" in targets["A"]
    for ref in ("B", "C", "D"):
        expr = targets[ref]
        assert "up{" in expr and "and on (job, instance)" in expr
        assert "mooncake_te_" in expr
    # Instant selectors can see older samples than a short dashboard range.
    # Intersect current reporters with the same in-range roster used for reachability.
    reachable = targets["B"].removesuffix(") or vector(0)")
    assert "[$__range]" in reachable
    assert targets["C"].startswith(reachable + " and on (job, instance)")
    assert targets["D"].startswith(f"({targets['C']}) / ")
    assert "> 0" in targets["D"]
