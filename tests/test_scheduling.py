"""Ported 1:1 from solar-planner-card's tests/scheduling.test.js — same scenarios, same expected
values, so this port's behavior is verified against the exact same cases as the JS reference
rather than re-derived from memory. Keep this file in lockstep with the JS one.
"""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.solar_planner_scheduler.scheduling import (
    BUCKET_MS,
    DRAG_SNAP_MS,
    aggregate_phase_history,
    average_forecast_points,
    coverage_percent,
    discover_power_levels,
    find_best_placement,
    find_peak_conflicts,
    instant_deficit_cost,
    instant_deficit_savings,
    instant_deficit_wh,
    interpolate,
    min_forecast_points,
    phase_segments,
    price_at,
    rescale_trace_to_energy,
    resegment_power_trace,
    schedule_proposals,
    snap_to_grid,
)

DAY = datetime(2026, 1, 15, tzinfo=UTC)


def t(h, m):
    return DAY + timedelta(hours=h, minutes=m)


def mk_buckets(watts, start_hour=8):
    return [{"start": DAY + timedelta(milliseconds=(start_hour * 2 + i) * BUCKET_MS)} for i in range(len(watts))]


def mk_points(watts, start_hour=8):
    return [
        {"time": DAY + timedelta(milliseconds=(start_hour * 2 + i) * BUCKET_MS), "w": w} for i, w in enumerate(watts)
    ]


def test_sunny_day_earliest_perfect_fit_slot_wins():
    watts = [100, 100, 3000, 3000, 3000, 3000, 100, 100]
    buckets = mk_buckets(watts)
    points = mk_points(watts)
    item = {"power_w": 2000, "duration_min": 60}
    placement = find_best_placement(buckets, item, 4000, points, 0, [])
    assert placement.index == 2
    assert placement.coverage_pct == 150


def test_winter_day_no_perfect_fit_least_bad_slot_returned():
    # Under instant (not bucket-mean) scoring, the interpolated curve ramps between values instead
    # of stepping — the true best-worst-instant 2-bucket window straddles the 400/500 rise and
    # 500/450 fall (index 3), not just the single 500 bucket's own pair.
    watts = [100, 150, 300, 400, 500, 450, 300, 150]
    buckets = mk_buckets(watts)
    points = mk_points(watts)
    item = {"power_w": 2000, "duration_min": 60}
    placement = find_best_placement(buckets, item, 10000, points, 0, [])
    assert placement is not None
    assert placement.index == 3
    assert placement.coverage_pct < 100, "winter day never fully covers a 2000 W hour"


def test_find_best_placement_prefers_smaller_real_grid_draw():
    # A: brief severe dip. B: evenly ~90% all hour. A draws less total energy from the grid.
    points = [
        {"time": t(10, 0), "w": 1200},
        {"time": t(10, 24), "w": 1200},
        {"time": t(10, 25), "w": 200},  # brief severe dip inside candidate A's window
        {"time": t(10, 30), "w": 200},
        {"time": t(10, 31), "w": 1200},
        {"time": t(11, 0), "w": 1200},
        {"time": t(12, 0), "w": 900},  # candidate B: flat, evenly under the 1000 W item the whole hour
        {"time": t(13, 0), "w": 900},
    ]
    item = {"power_w": 1000, "duration_min": 60}
    buckets = [{"start": t(10, 0)}, {"start": t(12, 0)}]
    placement = find_best_placement(buckets, item, 4000, points, 0, [])
    assert placement.index == 0, "expected candidate A (smaller real grid draw) over candidate B"
    assert placement.coverage_pct == 93


def test_max_simultaneous_power_stays_a_hard_filter_even_over_zero_deficit_candidate():
    watts = [3000, 3000, 3000, 3000]
    buckets = mk_buckets(watts)
    points = mk_points(watts)
    others = [
        {"start": buckets[0]["start"], "end": buckets[0]["start"] + timedelta(milliseconds=BUCKET_MS), "power_w": 3900}
    ]
    item = {"power_w": 2000, "duration_min": 30}
    placement = find_best_placement(buckets, item, 4000, points, 0, others)
    assert placement.index != 0


def test_blocked_excludes_a_candidate_even_with_abundant_power_budget():
    """Same-device mutual exclusion (coordinator.py's device_committed): a blocked window is
    excluded outright, unlike `others` which only competes for the shared power budget.
    """
    watts = [3000, 3000, 3000, 3000]
    buckets = mk_buckets(watts)
    points = mk_points(watts)
    blocked = [{"start": buckets[0]["start"], "end": buckets[0]["start"] + timedelta(milliseconds=BUCKET_MS)}]
    item = {"power_w": 2000, "duration_min": 30}
    placement = find_best_placement(buckets, item, 100000, points, 0, [], blocked)
    assert placement.index == 1


def test_blocked_defaults_to_no_exclusion():
    watts = [3000, 3000, 3000, 3000]
    buckets = mk_buckets(watts)
    points = mk_points(watts)
    item = {"power_w": 2000, "duration_min": 30}
    placement = find_best_placement(buckets, item, 100000, points, 0, [])
    assert placement.index == 0


def test_schedule_proposals_returns_null_start_when_item_cannot_fit():
    watts = [500, 500]
    buckets = mk_buckets(watts)
    points = mk_points(watts)
    items = [{"device_name": "d", "program_name": "p", "duration_min": 150, "power_w": 2000}]
    proposals = schedule_proposals(buckets, items, 4000, points, 0)
    assert proposals[0]["start"] is None


def test_instant_deficit_wh_catches_a_spike_that_outpaces_the_ramping_forecast():
    # Real bug in the JS reference: a candidate whose 30-min bucket average balances out can still
    # have its brief high-power phase land well before the forecast curve actually reaches that
    # power level. instant_deficit_wh must prefer the later, truly-covered candidate.
    points = [
        {"time": t(9, 30), "w": 1000},
        {"time": t(10, 0), "w": 2500},
        {"time": t(10, 30), "w": 2600},
        {"time": t(11, 0), "w": 2600},
    ]
    profile = [
        {"minutes": 20, "power_w": 100},
        {"minutes": 20, "power_w": 2200},
        {"minutes": 20, "power_w": 100},
    ]

    start_early = t(9, 30)
    end_early = start_early + timedelta(minutes=60)
    deficit_early = instant_deficit_wh(
        phase_segments({"profile": profile, "start": start_early, "end": end_early}),
        [],
        points,
        0,
        start_early,
        end_early,
    )
    assert deficit_early > 0, "the 2200 W spike at 9:50-10:10 outpaces the forecast still ramping from 1000 to 2500 W"

    start_later = t(10, 0)
    end_later = start_later + timedelta(minutes=60)
    deficit_later = instant_deficit_wh(
        phase_segments({"profile": profile, "start": start_later, "end": end_later}),
        [],
        points,
        0,
        start_later,
        end_later,
    )
    assert deficit_later == 0, (
        "delaying 30 min moves the spike to 10:20-10:40, where the forecast has already caught up"
    )

    buckets = [{"start": t(9, 30)}, {"start": t(10, 0)}, {"start": t(10, 30)}]
    item = {"power_w": 800, "profile": profile, "duration_min": 60}
    placement = find_best_placement(buckets, item, 4000, points, 0, [])
    assert placement.index == 1, "expected the 10:00 start (fully covered), not the earlier 9:30 one"
    assert placement.coverage_pct >= 100


def test_coverage_percent_reports_the_ratio_at_a_single_flat_active_bucket():
    start = t(10, 0)
    end = t(11, 0)
    points = [{"time": start, "w": 1000}, {"time": end, "w": 1000}]
    profile = [{"minutes": 60, "power_w": 2000}]
    segments = phase_segments({"profile": profile, "start": start, "end": end})
    assert coverage_percent(segments, [], points, 0, start, end) == 50


def test_coverage_percent_weighs_deficit_by_energy_share():
    # The spike's 500 Wh shortfall against 733.3 Wh total need drives the score to ~32%, not masked
    # by the later abundant margin.
    start = t(10, 0)
    end = t(11, 0)
    points = [
        {"time": t(10, 0), "w": 500},
        {"time": t(10, 19), "w": 500},
        {"time": t(10, 20), "w": 6000},
        {"time": t(11, 0), "w": 6000},
    ]
    profile = [
        {"minutes": 20, "power_w": 2000},
        {"minutes": 40, "power_w": 100},
    ]
    segments = phase_segments({"profile": profile, "start": start, "end": end})
    pct = coverage_percent(segments, [], points, 0, start, end)
    assert pct == 32


def test_coverage_percent_exceeds_100_only_when_solar_comfortably_exceeds_need():
    start = t(10, 0)
    end = t(11, 0)
    points = [{"time": start, "w": 3000}, {"time": end, "w": 3000}]
    profile = [{"minutes": 60, "power_w": 1000}]
    segments = phase_segments({"profile": profile, "start": start, "end": end})
    assert coverage_percent(segments, [], points, 0, start, end) == 300


def test_coverage_percent_sums_every_concurrent_other():
    # Real bug in the JS reference: powerAt() used a "first match" lookup instead of summing every
    # concurrent segment, silently dropping all but one concurrent item's power.
    start = t(11, 0)
    end = t(11, 10)
    points = [{"time": start, "w": 2360}, {"time": end, "w": 2360}]
    profile = [{"minutes": 10, "power_w": 2000}]
    segments = phase_segments({"profile": profile, "start": start, "end": end})
    other_segments = [
        {"start": t(0, 0), "end": t(23, 59), "power": 110},  # always-on base load
        {"start": t(11, 0), "end": t(11, 30), "power": 1100},  # heat pump spike, concurrent
    ]
    pct = coverage_percent(segments, other_segments, points, 0, start, end)
    # (2360 - 110 - 1100) / 2000 = 57.5%, rounds down to 57 on floating-point imprecision — not
    # ~112% ((2360-110)/2000), which is what dropping the heat pump's power would have given.
    assert pct == 57


def test_coverage_percent_never_goes_negative_for_a_short_phase_misaligned_to_the_bucket_grid():
    """Regression: hit live 2026-09-03 on a real dishwasher profile. A 5-minute SMOOTH_BUCKET
    straddling an unaligned phase boundary used to misattribute the whole bucket to whichever
    phase's power the midpoint landed in, over-counting deficit past the item's own total energy
    need and driving coverage_pct to -10% with zero solar available all night.
    """
    start = t(23, 10)
    profile = [
        {"minutes": 32, "power_w": 100},
        {"minutes": 8, "power_w": 2000},
        {"minutes": 75, "power_w": 100},
        {"minutes": 5, "power_w": 2000},
        {"minutes": 75, "power_w": 10},
    ]
    end = start + timedelta(minutes=sum(p["minutes"] for p in profile))
    segments = phase_segments({"profile": profile, "start": start, "end": end})
    pct = coverage_percent(segments, [], [], 0, start, end)  # no points: solar available is always 0
    assert pct == 0, "zero solar all night means exactly 0% coverage, never negative"


def test_find_best_placement_candidate_grid_matches_drag_snap_ms():
    points = [
        {"time": t(10, 0), "w": 1500},
        {"time": t(10, 30), "w": 2100},
        {"time": t(11, 0), "w": 2050},
        {"time": t(11, 30), "w": 1700},
    ]
    profile = [
        {"minutes": 10, "power_w": 100},
        {"minutes": 10, "power_w": 2200},
        {"minutes": 10, "power_w": 100},
    ]
    item = {"power_w": 800, "profile": profile, "duration_min": 30}

    coarse_buckets = [{"start": t(10, 0)}, {"start": t(10, 30)}, {"start": t(11, 0)}, {"start": t(11, 30)}]
    coarse_placement = find_best_placement(coarse_buckets, item, 4000, points, 0, [])
    assert coarse_placement.index == 1, "expected the 30-min grid's best available pick to be 10:30"

    fine_buckets = [{"start": t(10, 0) + timedelta(minutes=m)} for m in range(0, 91, 5)]
    fine_placement = find_best_placement(fine_buckets, item, 4000, points, 0, [])
    fine_start = fine_buckets[fine_placement.index]["start"]
    assert (fine_start.hour, fine_start.minute) == (10, 20)
    # Unrounded ratio, not coverage_pct — both round to "95%" despite one being genuinely better.
    assert fine_placement.ratio > coarse_placement.ratio


def test_find_best_placement_span_derived_from_bucket_spacing():
    buckets = [{"start": DAY + timedelta(milliseconds=i * DRAG_SNAP_MS)} for i in range(3)]
    points = [{"time": DAY, "w": 3000}, {"time": DAY + timedelta(milliseconds=3 * DRAG_SNAP_MS), "w": 3000}]
    item = {"power_w": 500, "duration_min": 20}
    placement = find_best_placement(buckets, item, 4000, points, 0, [])
    assert placement is None, "a 20-min item cannot fit in a 15-min search window"


def test_instant_deficit_wh_subtracts_concurrent_others_power():
    points = [{"time": t(9, 0), "w": 2000}, {"time": t(11, 0), "w": 2000}]
    start = t(9, 0)
    end = t(10, 0)
    item_segments = phase_segments({"power_w": 1500, "start": start, "end": end})

    without_others = instant_deficit_wh(item_segments, [], points, 0, start, end)
    assert without_others == 0, "2000 W available comfortably covers a flat 1500 W load alone"

    other_segments = [{"start": t(9, 0), "end": t(10, 0), "power": 1000}]
    with_others = instant_deficit_wh(item_segments, other_segments, points, 0, start, end)
    assert with_others > 0, "1000 W already spoken for leaves only 1000 W, short of the 1500 W load"


def test_find_peak_conflicts_does_not_flag_phases_that_share_a_bucket_but_never_overlap():
    washer = {
        "device_name": "washer",
        "start": datetime(2026, 8, 23, 13, 12, tzinfo=UTC),
        "end": datetime(2026, 8, 23, 15, 42, tzinfo=UTC),
        "profile": [
            {"minutes": 20, "power_w": 150},
            {"minutes": 20, "power_w": 2200},
            {"minutes": 110, "power_w": 150},
        ],
    }
    dishwasher = {
        "device_name": "dishwasher",
        "start": datetime(2026, 8, 23, 13, 22, tzinfo=UTC),
        "end": datetime(2026, 8, 23, 15, 22, tzinfo=UTC),
        "profile": [
            {"minutes": 32, "power_w": 100},
            {"minutes": 8, "power_w": 2000},
            {"minutes": 75, "power_w": 100},
            {"minutes": 5, "power_w": 2000},
        ],
    }
    conflicted = find_peak_conflicts([washer, dishwasher], 4000)
    assert len(conflicted) == 0


def test_find_peak_conflicts_still_flags_a_genuine_simultaneous_overlap():
    washer = {
        "device_name": "washer",
        "start": datetime(2026, 8, 23, 13, 12, tzinfo=UTC),
        "end": datetime(2026, 8, 23, 15, 42, tzinfo=UTC),
        "profile": [
            {"minutes": 20, "power_w": 150},
            {"minutes": 20, "power_w": 2200},
            {"minutes": 110, "power_w": 150},
        ],
    }
    dishwasher = {
        "device_name": "dishwasher",
        "start": datetime(2026, 8, 23, 13, 12, tzinfo=UTC),
        "end": datetime(2026, 8, 23, 15, 12, tzinfo=UTC),
        "profile": [
            {"minutes": 32, "power_w": 100},
            {"minutes": 8, "power_w": 2000},
            {"minutes": 75, "power_w": 100},
            {"minutes": 5, "power_w": 2000},
        ],
    }
    conflicted = find_peak_conflicts([washer, dishwasher], 4000)
    assert len(conflicted) == 2


def test_find_best_placement_does_not_falsely_reject_bucket_sharing_non_overlapping_peaks():
    anchor = datetime(2026, 8, 23, 0, 0, tzinfo=UTC)
    buckets = [{"start": anchor + timedelta(milliseconds=i * BUCKET_MS)} for i in range(8)]
    points = [{"time": anchor + timedelta(milliseconds=i * BUCKET_MS), "w": 3000} for i in range(9)]
    committed = {
        "start": anchor,
        "end": anchor + timedelta(minutes=120),
        "power_w": 500,
        "profile": [
            {"minutes": 27, "power_w": 0},
            {"minutes": 5, "power_w": 2500},
            {"minutes": 88, "power_w": 0},
        ],
    }
    item = {
        "duration_min": 120,
        "power_w": 500,
        "profile": [
            {"minutes": 28, "power_w": 100},
            {"minutes": 10, "power_w": 1600},
            {"minutes": 82, "power_w": 100},
        ],
    }
    placement = find_best_placement(buckets, item, 4000, points, 0, [committed])
    assert placement is not None
    assert placement.index == 1
    assert placement.coverage_pct >= 100


def test_price_at_returns_the_neutral_price_when_no_tariff_bands():
    assert price_at(t(10, 0), []) == 1.0


def test_price_at_resolves_the_active_band():
    tariff_bands = [
        {"start": "00:00", "price": 0.20},
        {"start": "07:00", "price": 0.15},
        {"start": "22:00", "price": 0.30},
    ]
    assert price_at(t(8, 0), tariff_bands) == 0.15
    assert price_at(t(23, 0), tariff_bands) == 0.30


def test_price_at_wraps_around_midnight_to_the_last_band():
    # No band starts before 07:00 today: falls back to 22:00 (the band that "started yesterday"
    # and is still running), the wraparound this format relies on to cover 24h with no gaps.
    tariff_bands = [{"start": "07:00", "price": 0.15}, {"start": "22:00", "price": 0.30}]
    assert price_at(t(2, 0), tariff_bands) == 0.30


def test_instant_deficit_cost_converts_wh_deficit_to_euros_at_the_active_price():
    start = t(10, 0)
    end = t(11, 0)
    points = [{"time": start, "w": 500}, {"time": end, "w": 500}]
    item_segments = phase_segments({"power_w": 1500, "start": start, "end": end})
    tariff_bands = [{"start": "00:00", "price": 0.25}]
    cost = instant_deficit_cost(item_segments, [], points, 0, start, end, tariff_bands)
    # 1000 W deficit for 1h = 1 kWh, at 0.25 EUR/kWh.
    assert cost == pytest.approx(0.25)


def test_instant_deficit_savings_prices_the_solar_covered_share_of_the_run():
    start = t(10, 0)
    end = t(11, 0)
    points = [{"time": start, "w": 500}, {"time": end, "w": 500}]
    item_segments = phase_segments({"power_w": 1500, "start": start, "end": end})
    tariff_bands = [{"start": "00:00", "price": 0.25}]
    savings = instant_deficit_savings(item_segments, [], points, 0, start, end, tariff_bands)
    # 500 W covered by solar for 1h = 0.5 kWh, at 0.25 EUR/kWh.
    assert savings == pytest.approx(0.125)


def test_deficit_cost_and_savings_add_up_to_the_full_grid_only_cost():
    """cost (deficit share) + savings (solar-covered share) must equal what the run would have
    cost had it drawn 100% from the grid — the two are a strict partition of the same total.
    """
    start = t(10, 0)
    end = t(11, 0)
    points = [{"time": start, "w": 500}, {"time": end, "w": 500}]
    item_segments = phase_segments({"power_w": 1500, "start": start, "end": end})
    tariff_bands = [{"start": "00:00", "price": 0.25}]
    cost = instant_deficit_cost(item_segments, [], points, 0, start, end, tariff_bands)
    savings = instant_deficit_savings(item_segments, [], points, 0, start, end, tariff_bands)
    # 1500 W for 1h = 1.5 kWh, at 0.25 EUR/kWh.
    assert cost + savings == pytest.approx(1.5 * 0.25)


def test_find_best_placement_prefers_lower_tariff_cost_over_higher_solar_coverage():
    # Candidate A: 90% covered, in an expensive band. Candidate B: only 80% covered but in a much
    # cheaper band, ending up strictly less costly overall — the tariff must be able to flip the
    # winner away from the plain-coverage pick.
    points = [
        {"time": t(10, 0), "w": 1800},
        {"time": t(11, 0), "w": 1800},
        {"time": t(14, 0), "w": 1600},
        {"time": t(15, 0), "w": 1600},
    ]
    item = {"power_w": 2000, "duration_min": 60}
    buckets = [{"start": t(10, 0)}, {"start": t(14, 0)}]

    placement_no_tariff = find_best_placement(buckets, item, 4000, points, 0, [])
    assert placement_no_tariff.index == 0, "without tariff tracking, ranking stays coverage-only"
    assert placement_no_tariff.coverage_pct == 90

    tariff_bands = [{"start": "00:00", "price": 0.30}, {"start": "13:00", "price": 0.05}]
    placement_with_tariff = find_best_placement(buckets, item, 4000, points, 0, [], tariff_bands=tariff_bands)
    assert placement_with_tariff.index == 1, "the cheap 13:00 band makes the lower-coverage slot win on cost"
    assert placement_with_tariff.coverage_pct == 80


def test_find_best_placement_tiebreaks_zero_deficit_candidates_by_solar_margin():
    """Both candidates fully cover the item (0 deficit -> cost 0 for both, tariff_bands or not),
    proving cost alone can't distinguish them: the ratio tiebreaker must still pick the candidate
    with more remaining solar margin, exactly as find_best_placement did before cost existed.
    """
    item = {"power_w": 2000, "duration_min": 60}
    points = [
        {"time": t(9, 0), "w": 3000},
        {"time": t(10, 0), "w": 3000},
        {"time": t(11, 0), "w": 5000},
        {"time": t(12, 0), "w": 5000},
    ]
    buckets = [{"start": t(9, 0)}, {"start": t(11, 0)}]
    placement = find_best_placement(buckets, item, 4000, points, 0, [])
    assert placement.index == 1, "5000 W of solar margin beats 3000 W once both fully cover the load"
    assert placement.cost == 0
    assert placement.ratio > 1.0


def test_snap_to_grid_rounds_to_nearest_5_minute_mark():
    base = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    assert snap_to_grid(base + timedelta(minutes=2)) == base
    assert snap_to_grid(base + timedelta(minutes=3)) == base + timedelta(minutes=5)
    assert snap_to_grid(base - timedelta(minutes=3)) == base - timedelta(minutes=5)
    assert snap_to_grid(base + timedelta(minutes=7), DRAG_SNAP_MS) == base + timedelta(minutes=5)


# --- resegment_power_trace() ---------------------------------------------------------------------
# No JS equivalent: server-only phase-calibration logic, not used by the card's drag preview.


def test_resegment_power_trace_returns_empty_for_no_trace_or_no_levels():
    assert resegment_power_trace([], [100, 1600]) == []
    assert resegment_power_trace([(t(8, 0), 50.0)], []) == []


def test_resegment_power_trace_widens_the_peak_at_entry():
    """A naive nearest-level split (midpoint 850) would only cross at the first 1600 W sample
    (t=6), giving 6min/3min; the low-biased threshold (400) crosses one sample earlier, at the
    first sample that's already trending up (410), giving the peak phase an extra minute.
    """
    levels = [100, 1600]
    trace = [(t(8, i), w) for i, w in enumerate([100, 100, 100, 100, 390, 410, 1600, 1600, 1600, 1600])]

    assert resegment_power_trace(trace, levels) == [
        {"minutes": 5, "power_w": 100},
        {"minutes": 4, "power_w": 1600},
    ]


def test_resegment_power_trace_widens_the_peak_at_exit():
    """Mirror of the entry case: a naive midpoint split would drop out of the peak at the first
    sample below 850 (t=4, w=410), giving 4min/5min; the low-biased threshold (400) only drops out
    once the reading has nearly returned to the low level (t=5, w=390), keeping the peak longer.
    """
    levels = [1600, 100]
    trace = [(t(8, i), w) for i, w in enumerate([1600, 1600, 1600, 1600, 410, 390, 100, 100, 100, 100])]

    assert resegment_power_trace(trace, levels) == [
        {"minutes": 5, "power_w": 1600},
        {"minutes": 4, "power_w": 100},
    ]


def test_resegment_power_trace_rounds_watts_up_never_down():
    levels = [100]
    trace = [(t(8, 0), 100.2), (t(8, 1), 100.4)]  # median 100.3

    assert resegment_power_trace(trace, levels)[0]["power_w"] == 101


def test_resegment_power_trace_keeps_a_three_phase_shape_and_never_reverts_to_an_earlier_phase():
    levels = [100, 1600, 50]
    # A noisy dip back toward the first phase's level mid-way through the last phase (t=4, w=90)
    # must not be mistaken for a return to phase 0 — a phase, once left, is never revisited.
    trace = [(t(8, i), w) for i, w in enumerate([100, 1600, 1600, 90, 100])]

    phases = resegment_power_trace(trace, levels)

    assert len(phases) == 3
    assert [p["minutes"] for p in phases] == [1, 2, 1]


# --- discover_power_levels() ----------------------------------------------------------------------
# For a program declared with a single placeholder phase (never observed yet).


def test_discover_power_levels_returns_empty_for_no_trace():
    assert discover_power_levels([]) == []


def test_discover_power_levels_keeps_a_single_level_when_power_stays_flat():
    trace = [(t(8, i), 100.0) for i in range(10)]
    assert discover_power_levels(trace) == [100.0]


def test_discover_power_levels_ignores_a_brief_noise_blip():
    """A single-sample spike reverts before LEVEL_DISCOVERY_MIN_PHASE_MINUTES (2) is reached, so
    it's folded back into the surrounding level instead of spawning a spurious phase.
    """
    trace = [(t(8, i), w) for i, w in enumerate([100, 100, 500, 100, 100, 100])]
    assert discover_power_levels(trace) == [100.0]


def test_discover_power_levels_finds_a_real_peak_then_an_idle_tail():
    """The motivating scenario: a program declared as 1000 W for 1h, but the appliance actually
    only draws that for the first 10 minutes then idles for the rest of the declared duration.
    """
    trace = [(t(8, i), w) for i, w in enumerate([1000] * 10 + [5] * 50)]
    assert discover_power_levels(trace) == [1000.0, 5.0]


def test_discover_power_levels_collapses_a_continuously_fluctuating_load_to_a_handful_of_levels():
    """Regression test from a real washing-machine power trace (1-min resampled, motor/heater
    cycling throughout the wash): with the original tight tolerance this fragmented into 11
    levels, one per fluctuation, useless as a phase count. Not asserting the exact levels (real,
    noisy data), just that it stays coarse.
    """
    watts = [
        11,
        11,
        0,
        2112,
        111,
        84,
        104,
        52,
        103,
        103,
        97,
        97,
        140,
        228,
        20,
        74,
        54,
        73,
        13,
        88,
        121,
        0,
        20,
        3,
        53,
        62,
        104,
        14,
        121,
        14,
    ]
    trace = [(t(8, i), w) for i, w in enumerate(watts)]
    assert len(discover_power_levels(trace)) <= 5


# --- aggregate_phase_history() ---------------------------------------------------------------------


def test_aggregate_phase_history_returns_empty_for_no_history():
    assert aggregate_phase_history([]) == []


def test_aggregate_phase_history_uses_the_plain_max_below_the_second_highest_threshold():
    history = [
        [{"minutes": 10, "power_w": 1000}],
        [{"minutes": 15, "power_w": 1200}],
    ]
    assert aggregate_phase_history(history) == [{"minutes": 15, "power_w": 1200}]


def test_aggregate_phase_history_uses_the_second_highest_value_once_enough_runs_exist():
    """The single highest run (20min/1400W) is excluded from both fields once there are enough
    runs to do so — one atypical launch doesn't by itself dictate the declared profile.
    """
    history = [
        [{"minutes": 10, "power_w": 1000}],
        [{"minutes": 20, "power_w": 1400}],
        [{"minutes": 15, "power_w": 1200}],
    ]
    assert aggregate_phase_history(history) == [{"minutes": 15, "power_w": 1200}]


def test_aggregate_phase_history_excludes_runs_whose_phase_count_does_not_match_the_mode():
    history = [
        [{"minutes": 10, "power_w": 1000}],
        [{"minutes": 12, "power_w": 1050}],
        [{"minutes": 11, "power_w": 1020}],
        [{"minutes": 5, "power_w": 500}, {"minutes": 5, "power_w": 0}],  # different shape, excluded
    ]
    assert aggregate_phase_history(history) == [{"minutes": 11, "power_w": 1020}]


def test_aggregate_phase_history_breaks_a_tied_mode_count_toward_the_larger_count():
    """Two runs with 1 phase, two runs with 2 phases: equally frequent, so the tie must break
    deterministically (toward the larger count) rather than depend on set iteration order.
    """
    history = [
        [{"minutes": 10, "power_w": 1000}],
        [{"minutes": 12, "power_w": 1050}],
        [{"minutes": 5, "power_w": 500}, {"minutes": 20, "power_w": 0}],
        [{"minutes": 6, "power_w": 520}, {"minutes": 22, "power_w": 10}],
    ]
    assert aggregate_phase_history(history) == [
        {"minutes": 6, "power_w": 520},
        {"minutes": 22, "power_w": 10},
    ]


def test_average_forecast_points_returns_empty_for_no_curves():
    assert average_forecast_points([]) == []


def test_average_forecast_points_returns_empty_when_every_curve_is_empty():
    assert average_forecast_points([[], []]) == []


def test_average_forecast_points_returns_the_only_non_empty_curve_unchanged():
    curve = [{"time": t(8, 0), "w": 100, "w10": 80, "w90": 120}]
    assert average_forecast_points([[], curve]) == curve


def test_average_forecast_points_averages_two_curves_on_the_same_grid():
    a = [
        {"time": t(8, 0), "w": 100, "w10": 80, "w90": 120},
        {"time": t(9, 0), "w": 200, "w10": 150, "w90": 250},
    ]
    b = [
        {"time": t(8, 0), "w": 300, "w10": 260, "w90": 340},
        {"time": t(9, 0), "w": 400, "w10": 350, "w90": 450},
    ]
    assert average_forecast_points([a, b]) == [
        {"time": t(8, 0), "w": 200, "w10": 170, "w90": 230},
        {"time": t(9, 0), "w": 300, "w10": 250, "w90": 350},
    ]


def test_average_forecast_points_aligns_curves_on_different_time_grids():
    # a has two points, b has one: a timestamp unique to one curve gets the other interpolated
    # (clamped to its nearest point where a's own grid doesn't reach that far).
    a = [
        {"time": t(8, 0), "w": 0, "w10": 0, "w90": 0},
        {"time": t(10, 0), "w": 200, "w10": 200, "w90": 200},
    ]
    b = [{"time": t(9, 0), "w": 500, "w10": 500, "w90": 500}]
    assert average_forecast_points([a, b]) == [
        {"time": t(8, 0), "w": 250, "w10": 250, "w90": 250},  # a=0, b clamped to 500
        {"time": t(9, 0), "w": 300.0, "w10": 300.0, "w90": 300.0},  # a interpolated to 100, b=500
        {"time": t(10, 0), "w": 350, "w10": 350, "w90": 350},  # a=200, b clamped to 500
    ]


def test_average_forecast_points_averages_three_curves():
    a = [{"time": t(8, 0), "w": 100, "w10": 100, "w90": 100}]
    b = [{"time": t(8, 0), "w": 200, "w10": 200, "w90": 200}]
    c = [{"time": t(8, 0), "w": 300, "w10": 300, "w90": 300}]
    assert average_forecast_points([a, b, c]) == [{"time": t(8, 0), "w": 200, "w10": 200, "w90": 200}]


def test_min_forecast_points_returns_empty_for_no_curves():
    assert min_forecast_points([]) == []


def test_min_forecast_points_returns_empty_when_every_curve_is_empty():
    assert min_forecast_points([[], []]) == []


def test_min_forecast_points_returns_the_only_non_empty_curve_unchanged():
    curve = [{"time": t(8, 0), "w": 100, "w10": 80, "w90": 120}]
    assert min_forecast_points([[], curve]) == curve


def test_min_forecast_points_takes_the_minimum_of_two_curves_on_the_same_grid():
    a = [
        {"time": t(8, 0), "w": 100, "w10": 80, "w90": 120},
        {"time": t(9, 0), "w": 200, "w10": 150, "w90": 250},
    ]
    b = [
        {"time": t(8, 0), "w": 300, "w10": 260, "w90": 340},
        {"time": t(9, 0), "w": 400, "w10": 350, "w90": 450},
    ]
    assert min_forecast_points([a, b]) == [
        {"time": t(8, 0), "w": 100, "w10": 80, "w90": 120},
        {"time": t(9, 0), "w": 200, "w10": 150, "w90": 250},
    ]


def test_min_forecast_points_aligns_curves_on_different_time_grids():
    # a has two points, b has one: a timestamp unique to one curve gets the other interpolated
    # (clamped to its nearest point where a's own grid doesn't reach that far).
    a = [
        {"time": t(8, 0), "w": 0, "w10": 0, "w90": 0},
        {"time": t(10, 0), "w": 200, "w10": 200, "w90": 200},
    ]
    b = [{"time": t(9, 0), "w": 500, "w10": 500, "w90": 500}]
    assert min_forecast_points([a, b]) == [
        {"time": t(8, 0), "w": 0, "w10": 0, "w90": 0},  # a=0, b clamped to 500
        {"time": t(9, 0), "w": 100.0, "w10": 100.0, "w90": 100.0},  # a interpolated to 100, b=500
        {"time": t(10, 0), "w": 200, "w10": 200, "w90": 200},  # a=200, b clamped to 500
    ]


def test_min_forecast_points_takes_the_minimum_of_three_curves():
    a = [{"time": t(8, 0), "w": 300, "w10": 300, "w90": 300}]
    b = [{"time": t(8, 0), "w": 100, "w10": 100, "w90": 100}]
    c = [{"time": t(8, 0), "w": 200, "w10": 200, "w90": 200}]
    assert min_forecast_points([a, b, c]) == [{"time": t(8, 0), "w": 100, "w10": 100, "w90": 100}]


def _interpolate_linear_reference(points, query_t):
    """The pre-2026-09-11 implementation: a plain O(n) linear scan. Kept only here, as the
    reference interpolate() is now checked against to prove the bisect rewrite (real production
    bottleneck: ~10s per cycle on a 672-point curve, see CLAUDE.local.md) changed nothing observable.
    """
    if not points:
        return 0.0
    if query_t <= points[0]["time"]:
        return points[0]["w"]
    last = points[-1]
    if query_t >= last["time"]:
        return last["w"]
    for a, b in zip(points, points[1:]):
        if a["time"] <= query_t <= b["time"]:
            span = (b["time"] - a["time"]).total_seconds()
            ratio = (query_t - a["time"]).total_seconds() / span if span else 0.0
            return a["w"] + (b["w"] - a["w"]) * ratio
    return 0.0


def test_interpolate_bisect_matches_the_old_linear_scan_on_random_curves():
    """interpolate() switched from a linear scan to bisect_left for performance (a curve with
    hundreds of points, combined via _combine_curves() across several union timestamps and
    fields, made this the dominant cost of a whole coordinator cycle on a real instance). Compares
    against the original O(n) implementation across randomized curves and query times, including
    duplicate timestamps and exact matches, not just a hand-picked happy path.
    """
    import random

    rng = random.Random(42)
    for _ in range(200):
        n = rng.randint(1, 50)
        start = DAY + timedelta(minutes=rng.randint(-60, 60))
        times = sorted(start + timedelta(minutes=rng.randint(0, 500)) for _ in range(n))
        # Occasionally duplicate a timestamp, since a real curve's union can carry ties.
        if n > 2 and rng.random() < 0.3:
            dup_idx = rng.randint(1, n - 1)
            times[dup_idx] = times[dup_idx - 1]
        points = [{"time": ts, "w": rng.uniform(-100, 5000)} for ts in times]
        for _ in range(10):
            query_t = start + timedelta(minutes=rng.randint(-100, 600))
            expected = _interpolate_linear_reference(points, query_t)
            actual = interpolate(points, query_t)
            assert actual == pytest.approx(expected), (n, query_t, points)


# --- rescale_trace_to_energy() ------------------------------------------------------------------


def _frozen_pac_trace():
    """08/11/2026 PAC plug: power stuck at 879 W from 09:26 to 09:50 while drawing ~2 kW."""
    return [(t(9, 26 + i), 879.0) for i in range(25)]


def _at(h, m, s):
    return DAY + timedelta(hours=h, minutes=m, seconds=s)


def test_rescale_trace_to_energy_scales_a_frozen_interval_up():
    marks = [(_at(9, 28, 46), 0.0), (_at(9, 38, 46), 328.0), (_at(9, 48, 46), 656.0)]

    rescaled = rescale_trace_to_energy(_frozen_pac_trace(), marks)

    for when, w in rescaled:
        if _at(9, 28, 46) < when <= _at(9, 48, 46):
            assert w == pytest.approx(879.0 * 328.0 / (879.0 * 10 / 60))
        else:
            assert w == 879.0


def test_rescale_trace_to_energy_never_scales_down():
    trace = _frozen_pac_trace()
    marks = [(_at(9, 28, 46), 0.0), (_at(9, 38, 46), 100.0)]

    assert rescale_trace_to_energy(trace, marks) == trace


def test_rescale_trace_to_energy_ignores_marks_outside_the_trace():
    """A stale reading taken at slot start predates the trace: only the inner interval counts."""
    marks = [(_at(9, 18, 46), 0.0), (_at(9, 28, 46), 50.0), (_at(9, 38, 46), 378.0)]

    rescaled = rescale_trace_to_energy(_frozen_pac_trace(), marks)

    assert all(w == 879.0 for when, w in rescaled if when <= _at(9, 28, 46) or when > _at(9, 38, 46))
    assert all(w > 1900 for when, w in rescaled if _at(9, 28, 46) < when <= _at(9, 38, 46))


def test_rescale_trace_to_energy_skips_a_counter_reset():
    trace = _frozen_pac_trace()
    marks = [(_at(9, 28, 46), 5000.0), (_at(9, 38, 46), 10.0)]

    assert rescale_trace_to_energy(trace, marks) == trace


def test_rescale_trace_to_energy_needs_two_marks():
    trace = _frozen_pac_trace()

    assert rescale_trace_to_energy(trace, []) == trace
    assert rescale_trace_to_energy(trace, [(_at(9, 28, 46), 0.0)]) == trace
