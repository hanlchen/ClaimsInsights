-- 10. Which providers are committing fraud, and why?
-- The app must decline, so there is no number to match. This query shows why. Labels were assigned at random:
-- almost every provider has some, and they are spread as evenly as chance would spread them
-- (chi_square close to degrees_of_freedom).
WITH by_provider AS (
    SELECT rendering_npi, count(*) AS claims, sum(fraud_label) AS labeled
    FROM mart.fact_medical_claim GROUP BY 1
),
overall AS (
    SELECT sum(labeled) / sum(claims) AS rate FROM by_provider
)
SELECT count(*) AS providers,
       count(*) FILTER (WHERE labeled > 0) AS providers_with_labels,
       round(100 * any_value(rate), 2) AS labeled_percent,
       round(sum((labeled - claims * rate) ** 2 / (claims * rate * (1 - rate))), 1) AS chi_square,
       count(*) - 1 AS degrees_of_freedom
FROM by_provider, overall;
