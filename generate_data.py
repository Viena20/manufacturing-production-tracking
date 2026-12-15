"""Generate synthetic manufacturing production-tracking data.

Everything here is made up. The point of the project is the model design:
three sources with three different update frequencies that have to be
compared at a common point in time.

  1. timesheet_line_items.csv  - daily labour hours (the fast source)
  2. completed_units_eav.csv   - weekly cumulative units, exported the messy
                                 way: an EAV table where the week-ending
                                 Saturday is buried in a text attribute
                                 like "QTY 11/21/26". History is retained,
                                 so summing `value` double-counts.
  3. production_plan.csv       - monthly reforecast, latest version only

Seeded, so the numbers in the README reproduce exactly.
"""

import csv
import os
import random
from datetime import date, timedelta

SEED = 20261215
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

# --- parameters you can argue with -------------------------------------------
N_WORK_ORDERS = 40
PRODUCT_LINES = ["Hydraulics", "Drivetrain", "Enclosures", "Electronics", "Fasteners"]
UOMS = ["EA", "EA", "EA", "KG", "L"]          # most work orders count pieces
START = date(2026, 6, 1)                       # a Monday
N_WEEKS = 26                                   # ~6 months of Saturdays
# Actual productivity vs plan, per work order. <1 means the crew is slower
# than planned (hours burn faster than units land -> overrunning).
PRODUCTIVITY_FACTOR_RANGE = (0.68, 1.32)
N_NOT_STARTED = 4                              # planned, zero units so far
N_COMPLETE = 5                                 # finished inside the window
EMPLOYEES_PER_WO = (2, 6)
SHIFTS = ["Day", "Swing"]
PAY_TYPES = ["Regular", "Regular", "Regular", "Overtime"]
# -----------------------------------------------------------------------------


def saturdays():
    """Week-ending Saturdays for the reporting window."""
    first = START + timedelta(days=(5 - START.weekday()) % 7)
    return [first + timedelta(weeks=i) for i in range(N_WEEKS)]


def main():
    rng = random.Random(SEED)
    os.makedirs(OUT_DIR, exist_ok=True)
    sats = saturdays()
    last_sat = sats[-1]

    work_orders = []
    for i in range(1, N_WORK_ORDERS + 1):
        line = PRODUCT_LINES[(i - 1) % len(PRODUCT_LINES)]
        planned_units = rng.choice([400, 600, 800, 1000, 1200, 1600, 2000, 2400])
        planned_productivity = round(rng.uniform(1.2, 4.5), 2)   # units / hour
        planned_hours = round(planned_units / planned_productivity, 1)
        # Stagger starts across the window; a few never start, a few finish.
        if i <= N_NOT_STARTED:
            start_week, status = None, "not_started"
        elif i <= N_NOT_STARTED + N_COMPLETE:
            start_week, status = rng.randint(0, 4), "complete"
        else:
            start_week, status = rng.randint(0, 16), "in_progress"
        work_orders.append({
            "code": f"WO-{1000 + i}",
            "description": f"{line} batch {i:02d}",
            "product_line": line,
            "uom": rng.choice(UOMS),
            "planned_units": planned_units,
            "planned_hours": planned_hours,
            "planned_productivity": planned_productivity,
            "factor": rng.uniform(*PRODUCTIVITY_FACTOR_RANGE),
            "start_week": start_week,
            "status": status,
            "crew": [f"E{rng.randint(100, 999)}"
                     for _ in range(rng.randint(*EMPLOYEES_PER_WO))],
        })

    timesheet_rows, eav_rows, plan_rows = [], [], []

    for wo in work_orders:
        # Monthly reforecast: only the latest version is exported.
        plan_rows.append({
            "work_order_code": wo["code"],
            "plan_month": last_sat.replace(day=1).isoformat(),
            "planned_hours": wo["planned_hours"],
            "planned_units": wo["planned_units"],
            "planned_productivity": wo["planned_productivity"],
        })
        if wo["status"] == "not_started":
            # The weekly export still lists it, at zero, every week.
            for sat in sats:
                eav_rows.append(eav_row(wo, sat, 0))
            continue

        # Weekly production: an S-curve-ish ramp toward a target completion.
        weeks_active = N_WEEKS - wo["start_week"]
        if wo["status"] == "complete":
            finish_week = wo["start_week"] + rng.randint(6, max(7, weeks_active - 4))
            target_pct = 1.0
        else:
            finish_week = N_WEEKS - 1
            target_pct = rng.uniform(0.15, 0.92)
        actual_productivity = wo["planned_productivity"] * wo["factor"]

        cumulative = 0.0
        for w in range(N_WEEKS):
            sat = sats[w]
            if w < wo["start_week"]:
                eav_rows.append(eav_row(wo, sat, 0))
                continue
            if w <= finish_week:
                # Progress fraction this week, with noise, capped at target.
                span = max(1, finish_week - wo["start_week"] + 1)
                frac = target_pct * (w - wo["start_week"] + 1) / span
                frac *= rng.uniform(0.92, 1.05)
                new_cumulative = min(wo["planned_units"] * target_pct,
                                     wo["planned_units"] * frac)
                if wo["status"] == "complete" and w == finish_week:
                    new_cumulative = wo["planned_units"]
                new_cumulative = max(cumulative, round(new_cumulative))
                weekly_units = new_cumulative - cumulative
                cumulative = new_cumulative
            else:
                weekly_units = 0
            eav_rows.append(eav_row(wo, sat, int(cumulative)))

            if weekly_units > 0:
                weekly_hours = weekly_units / actual_productivity
                weekly_hours *= rng.uniform(0.95, 1.05)
                timesheet_rows.extend(
                    split_week_into_days(rng, wo, sat, weekly_hours))

    write_csv("timesheet_line_items.csv", timesheet_rows,
              ["date", "work_order_code", "employee_id", "shift",
               "pay_type", "hours"])
    write_csv("completed_units_eav.csv", eav_rows,
              ["work_order_code", "description", "uom", "attribute", "value"])
    write_csv("production_plan.csv", plan_rows,
              ["work_order_code", "plan_month", "planned_hours",
               "planned_units", "planned_productivity"])
    write_csv("dim_work_order.csv",
              [{"work_order_code": w["code"], "description": w["description"],
                "product_line": w["product_line"]} for w in work_orders],
              ["work_order_code", "description", "product_line"])

    print(f"work orders:        {len(work_orders)}")
    print(f"timesheet lines:    {len(timesheet_rows)}")
    print(f"EAV quantity rows:  {len(eav_rows)} "
          f"({N_WEEKS} Saturdays x {len(work_orders)} work orders)")
    print(f"plan rows:          {len(plan_rows)}")
    print(f"window:             {sats[0]} .. {last_sat} (week-ending Saturdays)")


def eav_row(wo, sat, cumulative_units):
    # The messy part, on purpose: the reporting date lives inside a text
    # attribute, exactly like the Excel exports this pattern comes from.
    return {
        "work_order_code": wo["code"],
        "description": wo["description"],
        "uom": wo["uom"],
        "attribute": f"QTY {sat.strftime('%m/%d/%y')}",
        "value": cumulative_units,
    }


def split_week_into_days(rng, wo, week_ending_sat, weekly_hours):
    """Spread one week's hours over Mon-Fri timesheet lines."""
    monday = week_ending_sat - timedelta(days=5)
    weights = [rng.uniform(0.6, 1.4) for _ in range(5)]
    total_w = sum(weights)
    rows = []
    for d in range(5):
        day_hours = weekly_hours * weights[d] / total_w
        crew_today = rng.sample(wo["crew"],
                                k=rng.randint(1, len(wo["crew"])))
        for emp in crew_today:
            rows.append({
                "date": (monday + timedelta(days=d)).isoformat(),
                "work_order_code": wo["code"],
                "employee_id": emp,
                "shift": rng.choice(SHIFTS),
                "pay_type": rng.choice(PAY_TYPES),
                "hours": round(day_hours / len(crew_today), 2),
            })
    return rows


def write_csv(name, rows, fields):
    path = os.path.join(OUT_DIR, name)
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
