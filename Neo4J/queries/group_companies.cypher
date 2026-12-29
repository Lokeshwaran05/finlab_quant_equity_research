// Every company in one group today. Change the group name on the first line.
WITH 'Tata' AS wanted
MATCH (c:Company)-[p:PART_OF]->(g:`Group` {name: wanted})
WHERE p.`to` IS NULL
OPTIONAL MATCH (c)-[k:HAS_CAP]->(cap:Cap) WHERE k.`to` IS NULL
OPTIONAL MATCH (c)-[s:IN_SECTOR]->(sector:Sector) WHERE s.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, cap.name AS cap, sector.name AS sector
ORDER BY symbol;
