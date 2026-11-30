-- Performance Agent — usage tracking
-- Run once in BigQuery (scorecard-472412). Replace the table name if MEMORY_TABLE differs.

-- 1. Add the new logging columns to the existing memory table.
ALTER TABLE `scorecard-472412.agent_memory.questions`
  ADD COLUMN IF NOT EXISTS cost_usd FLOAT64,
  ADD COLUMN IF NOT EXISTS mode     STRING,
  ADD COLUMN IF NOT EXISTS model    STRING,
  ADD COLUMN IF NOT EXISTS files    ARRAY<STRING>;


-- 2. One row per question asked. This is the table to look at day to day.
CREATE OR REPLACE VIEW `scorecard-472412.agent_memory.v_questions` AS
SELECT
  DATETIME(created_at, 'Europe/London')      AS asked_at,
  DATE(created_at, 'Europe/London')          AS asked_on,
  slack_user                                 AS user_id,
  slack_channel                              AS channel_id,
  question,
  IFNULL(mode, 'chat')                       AS mode,
  model,
  steps,
  tokens,
  ROUND(IFNULL(cost_usd, 0), 4)              AS cost_usd,
  ROUND(IFNULL(cost_usd, 0) * 0.79, 4)       AS cost_gbp,
  ARRAY_LENGTH(IFNULL(files, []))            AS files_sent,
  ARRAY_LENGTH(IFNULL(sql_used, []))         AS queries_run,
  LENGTH(answer)                             AS answer_chars
FROM `scorecard-472412.agent_memory.questions`;


-- 3. Daily usage and spend.
CREATE OR REPLACE VIEW `scorecard-472412.agent_memory.v_daily` AS
SELECT
  asked_on,
  COUNT(*)                                   AS questions,
  COUNT(DISTINCT user_id)                    AS people,
  COUNTIF(mode = 'report')                   AS reports,
  SUM(files_sent)                            AS files_sent,
  ROUND(SUM(cost_gbp), 2)                    AS cost_gbp,
  ROUND(AVG(cost_gbp), 4)                    AS avg_cost_gbp,
  ROUND(AVG(steps), 1)                       AS avg_steps
FROM `scorecard-472412.agent_memory.v_questions`
GROUP BY asked_on
ORDER BY asked_on DESC;


-- 4. Who is using it.
CREATE OR REPLACE VIEW `scorecard-472412.agent_memory.v_by_user` AS
SELECT
  user_id,
  COUNT(*)                                   AS questions,
  MIN(asked_on)                              AS first_asked,
  MAX(asked_on)                              AS last_asked,
  ROUND(SUM(cost_gbp), 2)                    AS cost_gbp,
  COUNTIF(mode = 'report')                   AS reports
FROM `scorecard-472412.agent_memory.v_questions`
GROUP BY user_id
ORDER BY questions DESC;


-- 5. What people are asking about — keyword themes, last 30 days.
CREATE OR REPLACE VIEW `scorecard-472412.agent_memory.v_themes` AS
WITH tagged AS (
  SELECT
    asked_on,
    cost_gbp,
    CASE
      WHEN REGEXP_CONTAINS(LOWER(question), r'promo|offer|bogof|paid ad|discount')   THEN 'Promo & marketing'
      WHEN REGEXP_CONTAINS(LOWER(question), r'rating|review|uptime|cancel|refund|prep|delivery time') THEN 'Ops quality'
      WHEN REGEXP_CONTAINS(LOWER(question), r'item|menu|dish|sku|top sell')          THEN 'Menu & items'
      WHEN REGEXP_CONTAINS(LOWER(question), r'spain|spanish|eur')                    THEN 'Spain'
      WHEN REGEXP_CONTAINS(LOWER(question), r'conversion|new customer|repeat|funnel') THEN 'Customers & funnel'
      WHEN REGEXP_CONTAINS(LOWER(question), r'drop|decline|risk|worst|bottom|issue')  THEN 'Problem sites'
      WHEN REGEXP_CONTAINS(LOWER(question), r'gsv|sales|orders|aov|revenue|top')      THEN 'Sales & ranking'
      ELSE 'Other'
    END AS theme
  FROM `scorecard-472412.agent_memory.v_questions`
  WHERE asked_on >= DATE_SUB(CURRENT_DATE('Europe/London'), INTERVAL 30 DAY)
)
SELECT
  theme,
  COUNT(*)                                             AS questions,
  ROUND(100 * COUNT(*) / SUM(COUNT(*)) OVER (), 1)     AS pct_of_questions,
  ROUND(SUM(cost_gbp), 2)                              AS cost_gbp
FROM tagged
GROUP BY theme
ORDER BY questions DESC;


-- 6. Repeated questions — candidates for a saved report or a dashboard tile.
CREATE OR REPLACE VIEW `scorecard-472412.agent_memory.v_repeats` AS
SELECT
  LOWER(TRIM(question))                      AS question,
  COUNT(*)                                   AS times_asked,
  COUNT(DISTINCT user_id)                    AS people,
  MAX(asked_on)                              AS last_asked,
  ROUND(SUM(cost_gbp), 2)                    AS cost_gbp
FROM `scorecard-472412.agent_memory.v_questions`
GROUP BY 1
HAVING times_asked > 1
ORDER BY times_asked DESC, cost_gbp DESC;


-- 7. Questions that failed or were cut short — worth reading every week.
CREATE OR REPLACE VIEW `scorecard-472412.agent_memory.v_problems` AS
SELECT asked_at, user_id, mode, steps, cost_gbp, question
FROM `scorecard-472412.agent_memory.v_questions`
WHERE queries_run = 0
   OR steps >= 13
ORDER BY asked_at DESC;
