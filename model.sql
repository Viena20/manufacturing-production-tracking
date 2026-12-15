-- Manufacturing production tracking: semantic model in DuckDB SQL.
--
-- Three sources, three update frequencies:
--   fact_labour_hours   daily timesheet lines
--   fact_units_weekly   weekly CUMULATIVE units, history retained (EAV source)
--   fact_plan           monthly reforecast, latest version only
--
-- The design decisions that matter are commented where they happen.

-- ---------------------------------------------------------------------------
-- Raw loads
-- ---------------------------------------------------------------------------
CREATE OR REPLACE TABLE raw_timesheet AS
SELECT * FROM read_csv_auto('data/timesheet_line_items.csv');

CREATE OR REPLACE TABLE raw_units_eav AS
SELECT * FROM read_csv_auto('data/completed_units_eav.csv');

CREATE OR REPLACE TABLE raw_plan AS
SELECT * FROM read_csv_auto('data/production_plan.csv');

CREATE OR REPLACE TABLE dim_work_order AS
SELECT * FROM read_csv_auto('data/dim_work_order.csv');

-- ---------------------------------------------------------------------------
-- DimDate: one row per day, with the week-ending Saturday the plant reports
-- on. This is the shared time axis that lets a daily source and a weekly
-- source be compared at a common point in time.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE TABLE dim_date AS
SELECT
    d::DATE                                            AS date,
    year(d)                                            AS year,
    month(d)                                           AS month,
    strftime(d, '%Y-%m')                               AS year_month,
    -- Saturday of the week containing d (weeks end Saturday here)
    (d + ((6 - dayofweek(d) + 7) % 7) * INTERVAL 1 DAY)::DATE
                                                       AS week_ending_saturday,
    (d - ((dayofweek(d) + 1) % 7) * INTERVAL 1 DAY)::DATE
                                                       AS week_start
FROM generate_series(DATE '2026-06-01', DATE '2026-12-31', INTERVAL 1 DAY) AS t(d);

-- ---------------------------------------------------------------------------
-- Staging: parse the reporting date out of the EAV attribute text.
-- "QTY 11/21/26" -> DATE '2026-11-21'. Rows that do not parse are dropped
-- here rather than silently landing in the model with a null date.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE TABLE stg_units_weekly AS
SELECT
    work_order_code,
    description,
    uom,
    strptime(regexp_extract(attribute, '(\d{2}/\d{2}/\d{2})', 1),
             '%m/%d/%y')::DATE AS week_ending_saturday,
    value                       AS cumulative_units
FROM raw_units_eav
WHERE regexp_matches(attribute, '^QTY \d{2}/\d{2}/\d{2}$');

-- ---------------------------------------------------------------------------
-- Facts
-- ---------------------------------------------------------------------------
CREATE OR REPLACE TABLE fact_labour_hours AS
SELECT
    date::DATE        AS date,
    work_order_code,
    employee_id,
    shift,
    pay_type,
    hours
FROM raw_timesheet;

-- Weekly cumulative snapshots, history kept. NEVER sum cumulative_units
-- across weeks: 10, 25, 40, 60 sums to 135, but only 60 units exist.
CREATE OR REPLACE TABLE fact_units_weekly AS
SELECT work_order_code, week_ending_saturday, cumulative_units
FROM stg_units_weekly;

CREATE OR REPLACE TABLE fact_plan AS
SELECT work_order_code, plan_month::DATE AS plan_month,
       planned_hours, planned_units, planned_productivity
FROM raw_plan;

-- ---------------------------------------------------------------------------
-- Latest snapshot: the reporting model answers current-state questions, so
-- only the most recent cumulative value per work order enters it. This is
-- the line that prevents the double-count above. The trade-off is real:
-- no historical quantity trend and no as-of reporting. If users later need
-- either, keep the history and let DimDate drive the as-of selection.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW units_latest AS
SELECT work_order_code, week_ending_saturday, cumulative_units
FROM (
    SELECT *,
           row_number() OVER (PARTITION BY work_order_code
                              ORDER BY week_ending_saturday DESC) AS rn
    FROM fact_units_weekly
)
WHERE rn = 1;

CREATE OR REPLACE VIEW units_previous AS
SELECT work_order_code, week_ending_saturday, cumulative_units
FROM (
    SELECT *,
           row_number() OVER (PARTITION BY work_order_code
                              ORDER BY week_ending_saturday DESC) AS rn
    FROM fact_units_weekly
)
WHERE rn = 2;

-- ---------------------------------------------------------------------------
-- The tracker: one row per work order.
--
-- Frequencies are reconciled by comparing CUMULATIVE actuals against TOTAL
-- plan at the work-order level, instead of forcing daily alignment. The
-- monthly plan is never spread across days: the plant does not produce
-- evenly, so a daily plan would be false precision, and variance against a
-- made-up number means nothing.
--
-- "Period" is the most recent reporting week (week ending on the latest
-- Saturday in the quantity data). Period hours use DimDate to pick the
-- timesheet lines in that same week, so period productivity compares the
-- same seven days on both sides.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW tracker AS
WITH as_of AS (
    SELECT max(week_ending_saturday) AS latest_saturday FROM units_latest
),
hours AS (
    SELECT
        f.work_order_code,
        sum(f.hours) AS to_date_hours,
        sum(CASE WHEN dd.week_ending_saturday = (SELECT latest_saturday FROM as_of)
                 THEN f.hours ELSE 0 END) AS period_hours
    FROM fact_labour_hours f
    JOIN dim_date dd ON dd.date = f.date
    GROUP BY f.work_order_code
)
SELECT
    d.work_order_code,
    d.description,
    d.product_line,
    round(coalesce(h.period_hours, 0), 1)              AS period_hours,
    round(coalesce(h.to_date_hours, 0), 1)             AS to_date_hours,
    p.planned_hours,
    -- The dual % complete is the early warning: hours% ahead of units%
    -- means labour is burning faster than units are landing.
    round(coalesce(h.to_date_hours, 0) / p.planned_hours, 3)
                                                        AS pct_complete_hours,
    coalesce(u.cumulative_units, 0)
        - coalesce(prev.cumulative_units, 0)            AS period_units,
    coalesce(u.cumulative_units, 0)                     AS to_date_units,
    p.planned_units,
    round(coalesce(u.cumulative_units, 0)::DOUBLE / p.planned_units, 3)
                                                        AS pct_complete_units,
    round(coalesce(u.cumulative_units, 0)
          / nullif(h.to_date_hours, 0), 2)              AS to_date_productivity,
    round((coalesce(u.cumulative_units, 0)
           - coalesce(prev.cumulative_units, 0))
          / nullif(h.period_hours, 0), 2)               AS period_productivity,
    p.planned_productivity,
    round(p.planned_hours - coalesce(h.to_date_hours, 0), 1)
                                                        AS remaining_hours,
    p.planned_units - coalesce(u.cumulative_units, 0)   AS remaining_units,
    -- Projected final hours: what we have spent, plus the remaining units
    -- at the productivity we have actually demonstrated. Guarded against
    -- divide-by-zero for work orders that have not started.
    CASE
        WHEN coalesce(h.to_date_hours, 0) = 0
             OR coalesce(u.cumulative_units, 0) = 0
        THEN p.planned_hours
        ELSE round(h.to_date_hours
                   + (p.planned_units - u.cumulative_units)
                     / (u.cumulative_units / h.to_date_hours), 1)
    END                                                 AS projected_final_hours,
    CASE
        WHEN coalesce(u.cumulative_units, 0) = 0 THEN 'not started'
        WHEN u.cumulative_units >= p.planned_units THEN 'complete'
        WHEN coalesce(h.to_date_hours, 0) / p.planned_hours
             > u.cumulative_units::DOUBLE / p.planned_units + 0.05
        THEN 'overrunning'
        WHEN u.cumulative_units::DOUBLE / p.planned_units
             > coalesce(h.to_date_hours, 0) / p.planned_hours + 0.05
        THEN 'ahead'
        ELSE 'on track'
    END                                                 AS status
FROM dim_work_order d
JOIN fact_plan p           ON p.work_order_code = d.work_order_code
LEFT JOIN hours h          ON h.work_order_code = d.work_order_code
LEFT JOIN units_latest u   ON u.work_order_code = d.work_order_code
LEFT JOIN units_previous prev
                           ON prev.work_order_code = d.work_order_code;
