// Was a company in an index on a given day? Days before we first loaded the index are "unknown".
WITH 'TCS' AS wanted, 'Nifty 50' AS list, date() AS day
MATCH (:Company)-[any:MEMBER_OF]->(i:`Index` {name: list})
WITH wanted, i, day, min(any.`from`) AS first_loaded
OPTIONAL MATCH (:Company {symbol: wanted})-[m:MEMBER_OF]->(i)
WHERE m.`from` <= day AND (m.`to` IS NULL OR day < m.`to`)
RETURN wanted AS symbol, i.name AS index_name, day,
       CASE WHEN day < first_loaded THEN 'unknown'
            WHEN count(m) > 0 THEN 'yes' ELSE 'no' END AS member;
