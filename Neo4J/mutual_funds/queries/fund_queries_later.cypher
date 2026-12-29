// Bigger questions. Run them in the mutual fund database. Each one says what data it needs.
// 1 works for the funds whose holdings are loaded. 2 and 3 need more funds or months, and the savings
// in 4 need expense ratios (ter). 2, 3 and 4 were tested on made-up data only.
// If one returns nothing, first check that its data has been loaded.

// 1. How much two funds overlap, by number of stocks and by weight.
// Needs: holdings of both funds for the same month-end.
WITH 'Parag Parikh Flexi Cap Fund' AS first, 'HDFC Flexi Cap Fund' AS second
MATCH (a:Scheme) WHERE toLower(a.name) = toLower(first)
MATCH (b:Scheme) WHERE toLower(b.name) = toLower(second)
CALL (a, b) {            // the newest date that both funds have published
  MATCH (a)-[x:HOLDS]->()
  WITH b, collect(DISTINCT x.as_of) AS days
  MATCH (b)-[y:HOLDS]->() WHERE y.as_of IN days
  RETURN max(y.as_of) AS day
}
MATCH (a)-[x:HOLDS {as_of: day}]->(s:Security {asset_type: 'Equity'})<-[y:HOLDS {as_of: day}]-(b)
WITH a, b, day, count(s) AS shared,
     sum(CASE WHEN x.percent < y.percent THEN x.percent ELSE y.percent END) AS weight,
     COUNT { (a)-[:HOLDS {as_of: day}]->(:Security {asset_type: 'Equity'}) } AS in_a,
     COUNT { (b)-[:HOLDS {as_of: day}]->(:Security {asset_type: 'Equity'}) } AS in_b
RETURN day, shared AS shared_stocks,
       round(100.0 * shared / in_a, 2) AS pct_of_first_funds_stocks,
       round(100.0 * shared / in_b, 2) AS pct_of_second_funds_stocks,
       round(100.0 * shared / (in_a + in_b - shared), 2) AS pct_of_all_stocks,
       round(weight, 2) AS overlap_by_weight_pct;

// 2. Debt funds holding corporate bonds rated below AAA. Unrated bonds are listed too.
// Needs: debt funds and their holdings. rating_grade is the rating without the agency: "AA+".
// Short-term grades such as A1+ belong to commercial paper, which has its own asset_type.
MATCH (f:Scheme)-[c:IN_CATEGORY]->(k:FundCategory {asset_class: 'Debt'}) WHERE c.`to` IS NULL
CALL (f) { MATCH (f)-[x:HOLDS]->() RETURN max(x.as_of) AS day }
MATCH (f)-[h:HOLDS {as_of: day}]->(s:Security {asset_type: 'Corporate bond'})
WHERE h.rating_grade IS NULL OR h.rating_grade <> 'AAA'
RETURN f.name AS fund, k.name AS category, day, round(sum(h.percent), 2) AS pct_below_aaa_or_unrated,
       collect({bond: s.name, isin: s.isin, rating: coalesce(h.credit_rating, 'NOT RATED'),
                percent: h.percent}) AS bonds
ORDER BY pct_below_aaa_or_unrated DESC;

// 3. Stocks that at least 5 small-cap funds newly bought in the latest month.
// Needs: two month-ends in a row for 5 or more small-cap funds. A fund without the earlier month
// is left out, or all its stocks would look new.
MATCH (:Scheme)-[any:HOLDS]->()
WITH date.truncate('month', max(any.as_of)) AS this_month
WITH this_month, this_month - duration('P1M') AS month_before
MATCH (f:Scheme)-[c:IN_CATEGORY]->(:FundCategory {name: 'Small Cap Fund'})
WHERE c.`to` IS NULL
  AND EXISTS { MATCH (f)-[p:HOLDS]->() WHERE date.truncate('month', p.as_of) = month_before }
MATCH (f)-[h:HOLDS]->(s:Security {asset_type: 'Equity'})
WHERE date.truncate('month', h.as_of) = this_month
  AND NOT EXISTS {
    MATCH (f)-[p:HOLDS]->(s) WHERE date.truncate('month', p.as_of) = month_before
  }
WITH s, this_month, collect(DISTINCT f.name) AS funds, sum(h.market_value) AS bought
WHERE size(funds) >= 5
RETURN s.name AS stock, s.isin AS isin, this_month AS month, size(funds) AS new_funds, funds,
       bought AS market_value_of_new_positions
ORDER BY new_funds DESC, bought DESC;

// 4. The Direct-Growth twin of each Regular-Growth plan, and the yearly saving in rupees.
// Works now without the last two columns. Needs: ter (percent a year) on every plan.
// Put your own AMFI codes and amounts in the first line.
WITH [{amfi_code: '100177', value: 500000}, {amfi_code: '130502', value: 300000}] AS portfolio
UNWIND portfolio AS mine
MATCH (s:Scheme)-[a:HAS_PLAN]->(r:Plan {amfi_code: mine.amfi_code, plan: 'Regular', option: 'Growth'})
WHERE a.`to` IS NULL
OPTIONAL MATCH (s)-[b:HAS_PLAN]->(d:Plan {plan: 'Direct', option: 'Growth'}) WHERE b.`to` IS NULL
RETURN s.name AS scheme, mine.value AS invested, r.amfi_code AS regular_code,
       d.amfi_code AS direct_code, d.isin AS direct_isin, r.ter AS regular_ter, d.ter AS direct_ter,
       round(mine.value * (r.ter - d.ter) / 100.0, 0) AS saving_per_year
ORDER BY saving_per_year DESC;
