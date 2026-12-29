// Fund holdings.
// Loaded so far: the Small Cap funds of quant, HDFC, SBI and Axis. market_value is in lakh rupees.

// Which funds hold one stock. Give its NSE symbol; it is found by ISIN, not by name.
USE indiamutualfunds
WITH 'RBLBANK' AS wanted
MATCH (c:Company {symbol: wanted})<-[:ISSUED_BY]-(s:Security)<-[h:HOLDS]-(f:Scheme)
RETURN c.name AS company, h.as_of AS as_of, f.name AS fund, h.percent AS percent,
       h.quantity AS shares, h.market_value AS value_lakh
ORDER BY as_of DESC, percent DESC;

// Stocks held by the most funds in the newest month.
USE indiamutualfunds
MATCH (:Scheme)-[any:HOLDS]->()
WITH max(any.as_of) AS day
MATCH (f:Scheme)-[h:HOLDS {as_of: day}]->(s:Security {asset_type: 'Equity'})
WITH day, s, count(f) AS funds, collect(f.name + ' ' + toString(round(h.percent, 2)) + '%') AS held_by
WHERE funds > 1
RETURN day, s.name AS stock, funds, held_by
ORDER BY funds DESC, stock;

// How much of each fund is in one business group.
// Empty until rows in group_members.csv are marked reviewed=yes.
USE indiamutualfunds
WITH 'Tata' AS wanted
MATCH (g:Group {name: wanted})<-[p:PART_OF]-(c:Company)<-[:ISSUED_BY]-(:Security)<-[h:HOLDS]-(f:Scheme)
WHERE p.`to` IS NULL OR p.`to` > h.as_of
RETURN f.name AS fund, h.as_of AS as_of, round(sum(h.percent), 2) AS percent_in_group,
       collect(c.name) AS companies
ORDER BY as_of DESC, percent_in_group DESC;

// What each fund holds, by type. Cash, TREPS and futures are only in source/holdings.csv.
USE indiamutualfunds
MATCH (f:Scheme)-[h:HOLDS]->(s:Security)
RETURN f.name AS fund, h.as_of AS as_of, f.aum_cr AS aum_cr, s.asset_type AS type,
       count(*) AS holdings, round(sum(h.percent), 2) AS percent
ORDER BY fund, as_of DESC, percent DESC;
