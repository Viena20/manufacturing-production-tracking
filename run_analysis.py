"""Build the model in DuckDB, print the tracker, run the DQ checks.

Usage:  pip install duckdb && python3 generate_data.py && python3 run_analysis.py
"""

import os
import sys

try:
    import duckdb
except ImportError:
    sys.exit("duckdb is not installed: pip install duckdb")

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)  # model.sql reads data/*.csv by relative path


def main():
    con = duckdb.connect(":memory:")
    with open("model.sql") as f:
        con.execute(f.read())

    print("== row counts ==")
    for table in ["dim_work_order", "dim_date", "fact_labour_hours",
                  "fact_units_weekly", "fact_plan", "units_latest"]:
        n = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        print(f"  {table:<20} {n:>7,}")

    print("\n== why you never sum cumulative snapshots ==")
    naive, latest = con.execute("""
        SELECT (SELECT sum(cumulative_units) FROM fact_units_weekly),
               (SELECT sum(cumulative_units) FROM units_latest)
    """).fetchone()
    print(f"  SUM over all weekly snapshots : {naive:,} units (double-counts)")
    print(f"  latest snapshot only          : {latest:,} units (real)")

    print("\n== tracker (first 12 work orders) ==")
    rows = con.execute("""
        SELECT work_order_code, product_line, period_hours, to_date_hours,
               planned_hours, pct_complete_hours, period_units,
               to_date_units, planned_units, pct_complete_units,
               to_date_productivity, planned_productivity,
               remaining_hours, remaining_units, projected_final_hours, status
        FROM tracker ORDER BY work_order_code LIMIT 12
    """).fetchall()
    header = ["WO", "line", "per_h", "td_h", "plan_h", "%h", "per_u",
              "td_u", "plan_u", "%u", "prod", "plan_prod", "rem_h",
              "rem_u", "proj_final_h", "status"]
    print("  " + " ".join(f"{h:>11}" for h in header))
    for r in rows:
        print("  " + " ".join(f"{str(v):>11}" for v in r))

    print("\n== totals and status mix ==")
    tot = con.execute("""
        SELECT count(*), round(sum(to_date_hours), 0), sum(planned_hours),
               sum(to_date_units), sum(planned_units)
        FROM tracker
    """).fetchone()
    print(f"  work orders {tot[0]} | hours to date {tot[1]:,.0f} "
          f"of {tot[2]:,.0f} planned | units to date {tot[3]:,} "
          f"of {tot[4]:,} planned")
    for status, n in con.execute(
            "SELECT status, count(*) FROM tracker GROUP BY status "
            "ORDER BY count(*) DESC").fetchall():
        print(f"  {status:<12} {n}")

    print("\n== data-quality checks ==")
    checks = {
        "dim grain unique (one row per work order)":
            "SELECT count(*) FROM (SELECT work_order_code FROM dim_work_order "
            "GROUP BY 1 HAVING count(*) > 1)",
        "orphan keys in labour hours":
            "SELECT count(*) FROM fact_labour_hours f LEFT JOIN dim_work_order d "
            "ON d.work_order_code = f.work_order_code "
            "WHERE d.work_order_code IS NULL",
        "orphan keys in weekly units":
            "SELECT count(*) FROM fact_units_weekly f LEFT JOIN dim_work_order d "
            "ON d.work_order_code = f.work_order_code "
            "WHERE d.work_order_code IS NULL",
        "orphan keys in plan":
            "SELECT count(*) FROM fact_plan f LEFT JOIN dim_work_order d "
            "ON d.work_order_code = f.work_order_code "
            "WHERE d.work_order_code IS NULL",
        # Units % is bounded by construction. Hours % is NOT: going over
        # 100% of planned hours is exactly the overrun this report exists
        # to surface, so only negative values count as errors there.
        "% complete units outside [0, 1] or hours % negative":
            "SELECT count(*) FROM tracker WHERE pct_complete_hours < 0 "
            "OR pct_complete_units < 0 OR pct_complete_units > 1",
        "cumulative units decrease week over week (raw EAV)":
            "SELECT count(*) FROM (SELECT cumulative_units, "
            "lag(cumulative_units) OVER (PARTITION BY work_order_code "
            "ORDER BY week_ending_saturday) AS prev FROM fact_units_weekly) "
            "WHERE cumulative_units < prev",
        "latest snapshot rows != work order count":
            "SELECT abs((SELECT count(*) FROM units_latest) "
            "- (SELECT count(*) FROM dim_work_order))",
        "unparsed EAV attributes dropped in staging":
            "SELECT (SELECT count(*) FROM raw_units_eav) "
            "- (SELECT count(*) FROM stg_units_weekly)",
    }
    failed = 0
    for name, sql in checks.items():
        bad = con.execute(sql).fetchone()[0]
        print(f"  [{'PASS' if bad == 0 else 'FAIL'}] {name}: {bad}")
        failed += bad != 0
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
