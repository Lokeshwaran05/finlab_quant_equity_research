// Fund houses, categories and plans. "USE" picks the database, so any connection works.

// Every fund house with a scheme in one category. Change the category on the first line.
USE indiamutualfunds
WITH 'Small Cap Fund' AS wanted
MATCH (h:FundHouse)-[o:OFFERS]->(s:Scheme)-[c:IN_CATEGORY]->(k:FundCategory {name: wanted})
WHERE o.`to` IS NULL AND c.`to` IS NULL
RETURN h.name AS fund_house, s.name AS scheme, s.inception_date AS launched, k.mandate_rule AS rule
ORDER BY toLower(fund_house), scheme;

// Everything one fund house offers. Give its name without "Mutual Fund", in any letter case.
USE indiamutualfunds
WITH 'quant' AS wanted
MATCH (h:FundHouse)-[o:OFFERS]->(s:Scheme)-[c:IN_CATEGORY]->(k:FundCategory)
WHERE toLower(h.name) = toLower(wanted) + ' mutual fund' AND o.`to` IS NULL AND c.`to` IS NULL
RETURN k.name AS category, count(s) AS schemes, collect(s.name) AS names
ORDER BY category;

// The plans of one scheme: Direct or Regular, Growth or IDCW, with AMFI codes and ISINs.
// A plan that is still waiting for review is not in the graph: see source/scheme_plans.csv.
USE indiamutualfunds
WITH 'quant small cap fund' AS wanted
MATCH (s:Scheme)-[l:HAS_PLAN]->(p:Plan)
WHERE toLower(s.name) = toLower(wanted) AND l.`to` IS NULL
RETURN p.plan AS plan, p.option AS option, p.amfi_code AS amfi_code, p.isin AS isin,
       p.isin_reinvestment AS isin_reinvestment, p.name AS name
ORDER BY plan, option;
